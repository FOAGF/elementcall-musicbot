import asyncio
import html
import json
import os
import re
import logging
import time

from mautrix.client import Client
from mautrix.types import (
    TextMessageEventContent,
    EventType,
    MessageEvent,
    Filter,
    RelatesTo,
    InReplyTo,
    RelationType,
)
from mautrix.types.auth import LoginResponse

from core.ecmbot_config import ECMBotConfig
from core.ecmbot_command import ECMBotCommandProcesser

from mautrix.crypto import OlmMachine
from mautrix.crypto.store import PgCryptoStore, PgCryptoStateStore
from mautrix.crypto.cross_signing_key import CrossSigningSeeds
from mautrix.types.crypto import TrustState
from mautrix.errors.request import MatrixRequestError

from mautrix.util.async_db.aiosqlite import SQLiteDatabase
from mautrix.util.async_db.upgrade import UpgradeTable
from yarl import URL

import signal

logger = logging.getLogger(__name__)

class ECMBotClient:
    """Class for handle login and authorisation"""

    def __init__(self, config_file):
        self.config = ECMBotConfig() # Load basic configuration
        self.config.init_static(config_file)

        self.started = False
        self.client: Client = None
        self.device_id = None
        self.watch_room = None

        self._db_path = self.config.database
        self._db_url = None
        self.db = None

        # Explicit plugin list — no implicit/global registry. Each plugin
        # reads its own settings (enable / API_URL / DEFAULT_REAL_IP) from
        # the "plugins" section of config.json during registration.
        self.command_processer = ECMBotCommandProcesser(self.config)

        self.stop = False

    async def _login(self, device_id: str = None) -> LoginResponse:
        """
        login in with given credentials and server info
        """
        if device_id:
            data = await self.client.login(device_name="Python_bot", password=self.config.pwd, device_id=device_id)
        else:
            data = await self.client.login(device_name="Python_bot", password=self.config.pwd)
        return data

    async def _create_db(self) -> None:
        """
        Create database object. This function will also create database if not exist
        """
        self._db_path = os.path.abspath(self._db_path)
        self._db_url = URL(f"sqlite:///{self._db_path}")
        self.db = SQLiteDatabase(url=self._db_url, upgrade_table=UpgradeTable())
        await self.db.start()

    async def _create_crypto(self) -> None:
        """
        Create crypto objects.
        """
        # Create database and crypto stores
        await self._create_db()
        logger.info("Creating crypto with account %s", self.config.bot_id)
        logger.debug("Pickle key length: %d", len(self.config.pickle))
        crypto_store = PgCryptoStore(db=self.db, account_id=self.config.bot_id, pickle_key=self.config.pickle)
        await crypto_store.upgrade_table.upgrade(self.db)

        state_store = PgCryptoStateStore(db=self.db)
        await state_store.upgrade_table.upgrade(self.db)
        self.client.state_store = state_store

        await crypto_store.open()

        self.client.crypto = OlmMachine(self.client, crypto_store, state_store)

        crypto_device_id = await crypto_store.get_device_id()

        await self.client.crypto.load()

        # Set the device id if not exist
        if not crypto_device_id:
            await crypto_store.put_device_id(self.client.device_id)

        # Configure trust thresholds for encrypted room operation
        self.client.crypto.send_keys_min_trust = TrustState.UNVERIFIED
        self.client.crypto.share_keys_min_trust = TrustState.CROSS_SIGNED_TOFU

    async def _verify_session(self) -> None:
        """
        Verify the bot's own device using cross-signing.
        On first run, generates cross-signing keys and a recovery key.
        On subsequent runs, uses the stored recovery key to verify the device.
        HINT: This is a fix to second boot no session ID problem
        """
        recovery_key = self.config.recovery_key
        crypto = self.client.crypto

        if recovery_key:
            logger.info("Recovery key found (length=%d), verifying device with cross-signing...", len(recovery_key))
            # The server does not persist device identity keys across restarts in all
            # deployments. Force a re-upload so sign_own_device() can find them.
            crypto.account.shared = False
            await crypto.share_keys()
            try:
                await crypto.verify_with_recovery_key(recovery_key)
                logger.info("Device verified with recovery key.")
            except ValueError as e:
                logger.error("Failed to verify device with recovery key: %s", e)
                raise
        else:
            logger.info("No recovery key found, generating cross-signing keys...")
            try:
                recovery_key = await crypto.generate_recovery_key()
            except MatrixRequestError as e:
                if e.http_status == 401:
                    recovery_key = await self._generate_recovery_key_with_uia(e)
                else:
                    raise
            except Exception as e:
                recovery_key = await self._generate_recovery_key_with_uia(e)

            # Validate the recovery key before saving
            if not recovery_key or len(recovery_key) < 20:
                raise RuntimeError(
                    f"Generated recovery key appears invalid (length={len(recovery_key)}): {recovery_key!r}"
                )
            self.config.recovery_key = recovery_key
            logger.info("Recovery key generated (length=%d).", len(recovery_key))
            logger.debug("Recovery key value: %s", recovery_key)
            logger.warning("SAVE THIS RECOVERY KEY - it is needed to restore verification if the database is lost.")

    async def _generate_recovery_key_with_uia(self, error: Exception) -> str:
        """
        Retry recovery key generation with User-Interactive Authentication (password).
        Extracts the UIA session from the 401 error and retries the cross-signing key upload.
        """
        session = None
        try:
            if hasattr(error, "text") and error.text:
                uia_data = json.loads(error.text)
                session = uia_data.get("session")
            if not session:
                error_str = str(error)
                json_start = error_str.find("{")
                if json_start >= 0:
                    uia_data = json.loads(error_str[json_start:])
                    session = uia_data.get("session")
        except (json.JSONDecodeError, AttributeError):
            pass

        if not session:
            raise RuntimeError(
                f"Cannot extract UIA session from server response. "
                f"The server requires password re-authentication to set up cross-signing. "
                f"Original error: {error}"
            ) from error

        logger.info("Server requires re-authentication (UIA), retrying with password...")

        crypto = self.client.crypto
        seeds = CrossSigningSeeds.generate()
        ssss_key = await crypto.ssss.generate_and_upload_key(passphrase=None)
        await crypto._upload_cross_signing_keys_to_ssss(ssss_key, seeds)

        auth_dict = {
            "type": "m.login.password",
            "session": session,
            "user": self.config.bot_id,
            "password": self.config.pwd,
        }
        await crypto._publish_cross_signing_keys(seeds.to_keys(), auth=auth_dict)

        await crypto.ssss.set_default_key_id(ssss_key.id)
        await crypto.sign_own_device(crypto.own_identity)

        return ssss_key.recovery_key

    async def _deferred_verify_session(self) -> None:
        """
        Wait for device keys to be uploaded (after first sync), then verify session.
        """
        for _ in range(30):  # wait up to 30 seconds
            if self.client.crypto.account.shared:
                break
            await asyncio.sleep(1)
        else:
            logger.warning("Device keys not shared after 30s, attempting verification anyway...")

        try:
            await self._verify_session()
        except Exception as e:
            logger.error("Session verification failed: %s", e)
            logger.error("Traceback:", exc_info=True)
            logger.warning("The bot will still function, but its device may appear unverified to other users.")

    @staticmethod
    def _md_to_html(text: str) -> str:
        """Convert simple markdown to HTML for Matrix formatted messages."""
        text = html.escape(text)
        # Bold: **text**
        text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
        # Italic: _text_ (but not inside words or already-bold)
        text = re.sub(r'(?<!\*)_(.+?)_(?!\*)', r'<em>\1</em>', text)
        # Inline code: `text`
        text = re.sub(r'`([^`]+)`', r'<code>\1</code>', text)
        # Newlines -> <br>
        text = text.replace('\n', '<br>')
        return f"<body>{text}</body>"

    async def send(self, room: str, message: str, event: MessageEvent = None):
        try:
            relates_to = None
            if event is not None:
                # If the incoming message is already in a thread, continue that thread.
                # Otherwise, start a new thread rooted at the incoming message.
                thread_root_id = event.event_id
                if hasattr(event.content, 'relates_to') and event.content.relates_to:
                    if getattr(event.content.relates_to, 'rel_type', None) == RelationType.THREAD:
                        thread_root_id = event.content.relates_to.event_id or event.event_id

                relates_to = RelatesTo(
                    rel_type=RelationType.THREAD,
                    event_id=thread_root_id,
                    is_falling_back=True,
                    in_reply_to=InReplyTo(event_id=event.event_id),
                )
            content = TextMessageEventContent(
                msgtype="m.text",
                body=message,
                format="org.matrix.custom.html",
                formatted_body=self._md_to_html(message),
                relates_to=relates_to,
            )
            await self.client.send_message(room, content)
        except Exception as e:
            logger.error("Failed to send message to %s: %s", room, e)

    async def start(self) -> None:
        if self.started:
            return

        # Create client object
        self.client = Client(self.config.bot_id, base_url=self.config.base_url)

        if not self.config.device_id:
            logger.info("Config cache not found, logging in with password...")
            login_info = await self._login()

        else:
            logger.info("Config cache found, logging in with stored device_id...")
            login_info = await self._login(self.config.device_id)

        # Update config with login info
        self.config.device_id = login_info.device_id
        self.config.bot_id = login_info.user_id
        self.config.access_token = login_info.access_token

        # Persist default watch rooms into the runtime config (mirrors how
        # default_admin_user is written to the DB at command-processor
        # construction time), so default_watch_room stays part of the watch
        # list even after add-room replaces the runtime list. The runtime row
        # is guaranteed to exist here (created by the device_id set above), and
        # the merge is idempotent — it also repairs rows that were created
        # before defaults were persisted.
        room_config = json.loads(self.config.watch_room) if self.config.watch_room else []
        for room in self.config.default_watch_room:
            if room not in room_config:
                room_config.append(room)
        self.config.watch_room = json.dumps(room_config)

        # Simple test to make sure connection
        whoami = await self.client.whoami()
        self.device_id = whoami.device_id
        logger.info("Logged in as %s (device: %s)", whoami.user_id, whoami.device_id)

        await self._create_crypto()

        self.client.add_event_handler(EventType.TO_DEVICE_ENCRYPTED, self.client.crypto.handle_to_device_event)
        self.client.add_event_handler(EventType.ROOM_KEY_REQUEST, self.client.crypto.handle_room_key_request)

        logger.info("Crypto created.")

        # Skip initial events
        # self.client.ignore_initial_sync = True
        # self.client.ignore_first_sync = True
        self.started = True

        # Give command processor access to bot client for status commands
        self.command_processer.set_bot_client(self)

        # Record startup time so the message handler can ignore older messages.
        # Event timestamps are origin_server_ts in milliseconds, so store as seconds.
        self._start_time = time.time()

        # Create handler for incoming messages and start syncing
        await self.message_handler_task()
        logger.info("Watcher task created.")

        # Defer verification until after sync has started (device keys must be uploaded first)
        asyncio.create_task(self._deferred_verify_session())

        logger.info("Startup complete.")

    async def restart_sync(self):
        self.client.stop()
        print("Restarting sync...")
        await self.message_handler_task()

    async def message_handler_task(self):
        self.watch_room = self.config.watch_room if self.config.watch_room else json.dumps(self.config.default_watch_room)
        filter = Filter(event_format="client",
                            room={"rooms": json.loads(self.watch_room),
                                  "timeline": {"types":["m.room.*"], "not_senders": [self.config.bot_id], "limit": 1}})
        self.client.start(filter_data=filter)

        @self.client.on(EventType.ROOM_MESSAGE)
        async def handler(event: MessageEvent) -> None:
            if event.sender == self.config.bot_id:
                return
            body = getattr(event.content, "body", "")
            if not body:
                logger.warning("Received undecryptable or unsupported message in %s from %s",
                               event.room_id, event.sender)
                return

            # Ignore messages sent before the bot started to avoid processing old history
            if event.timestamp / 1000 < self._start_time:
                return

            logger.info("Received in %s by %s: %s", event.room_id, event.sender, body)

            if event.content['m.mentions'] and self.config.bot_id in event.content['m.mentions']['user_ids']:
                reply = await self.command_processer.process_command(event.sender, body[body.find(":") + 1:].strip())
                await self.send(event.room_id, reply, event)
                logger.info("Replied in %s.", event.room_id)


    async def logout(self):
        """
        Logout from the bot and stop all tasks.
        """
        while not self.stop:
            await asyncio.sleep(1)
        if self.started:
            self.client.stop()
            await self.client.logout()
            await self.db.stop()
        exit(0)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    b = ECMBotClient("config.json")
    def signal_handler(sig, frame):
        b.stop = True

    signal.signal(signal.SIGINT, signal_handler)

    task = loop.create_task(b.start())
    taskstop = loop.create_task(b.logout())
    loop.run_forever()
