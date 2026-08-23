import requests
import asyncio
import logging
from livekit import rtc
import json

from core.ecmbot_config import ECMBotConfig



class ECRoom:
    def __init__(self, bot_config: ECMBotConfig, room_id: str, delay: int = 15000, heartbeat_rate: int = 8,logger=None):
        self._config = bot_config
        self.room_id = room_id

        self._task = None
        self._delay = min(max(delay, 5000),60000)
        self._heartbeat_rate = int(self._delay * 0.6) \
            if heartbeat_rate >= self._delay / 1000 else heartbeat_rate

        self._headers = {
            "Authorization": f"Bearer {self._config.access_token}",
        }
        self.logger = logger if logger else logging.getLogger(__name__)


    async def connect(self, loop):
        room = rtc.Room(loop=loop)
        _data = self._request_jwt()
        jwt = _data.get("jwt")
        url = _data.get("url")
        try:
            await room.connect(
                url=url,
                token=jwt,
                options=rtc.RoomOptions(
                    auto_subscribe=True,
                )
            )
            self._request_msc3401()
            self.logger.info("connected to room %s", room.name)
            self._task = asyncio.create_task(self._heartbeat())
            return room
        except rtc.ConnectError as e:
            print(f"Failed to connect to the room: {e}")
            exit(1)

    def _request_token(self):
        _url = f"{self._config.base_url}/_matrix/client/v3/user/{self._config.bot_id}/openid/request_token"

        _r = requests.post(_url, headers=self._headers, data="{}")
        if _r.status_code != 200:
            raise Exception(f"Failed to request token: {_r.text}")
        self.logger.info(f"Token request response: {_r.json()}")
        return _r.json()

    def _request_jwt(self):
        _token = self._request_token()
        _url = f"{self._config.rtc_url}/sfu/get"
        _data = json.dumps({
            "device_id": self._config.device_id,
            "room": self.room_id,
            "openid_token": _token
        })
        _r = requests.post(_url, data=_data)
        if _r.status_code != 200:
            raise Exception(f"Failed to request JWT: {_r.text}")
        self.logger.info(f"JWT request response: {_r.json()}")
        return _r.json()

    def _request_msc3401(self):
        _url = (f"{self._config.base_url}/_matrix/client/v3/rooms/"
                f"{self.room_id}/state/org.matrix.msc3401.call.member/"
                f"_{self._config.bot_id}_{self._config.device_id}")
        _data2 = json.dumps({
            "application": "m.call",
            "call_id": "",
            "device_id": self._config.device_id,
            "expires": 14400000,
            "scope": "m.room",
            # """
            "focus_active": {"type": "livekit", "focus_selection": "oldest_membership"}, "foci_preferred": [
                {"type": "livekit", "livekit_service_url": f"{self._config.rtc_url}",
                 "livekit_alias": f"{self.room_id}"},
                {"type": "livekit", "livekit_service_url": f"{self._config.rtc_url}",
                 "livekit_alias": f"{self.room_id}"}]
            # """
        })
        _r = requests.put(_url + f"?org.matrix.msc4140.delay={self._delay}", data="{}", headers=self._headers)
        self.delay_id = _r.json().get("delay_id")
        _r = requests.put(_url, data=_data2, headers=self._headers)
        self.logger.info(_r.json())
        return _r.json()

    def _request_delayed_events(self, msg: str):
        _url = f"{self._config.base_url}/_matrix/client/unstable/org.matrix.msc4140/delayed_events/{self.delay_id}"
        _data = json.dumps({
            "action": msg
        })
        _r = requests.post(_url, headers=self._headers, data=_data,timeout=1)

    def disconnect(self):
        self._task.cancel()
        self._request_delayed_events("send")
        self.logger.info("Disconnected from room %s", self.room_id)

    async def _heartbeat(self):
        retries = 0
        while True:
            try:
                self._request_delayed_events("restart")
            except TimeoutError:
                retries += 1
                self.logger.warning(f"Heartbeat request timed out. #{retries} retry.")
                if retries >= 3:
                    self.logger.error("Max heartbeat retries reached. Disconnecting.")
                    break
                continue
            except Exception as e:
                self.logger.error(f"Heartbeat error: {e}")
            retries = 0
            await asyncio.sleep(self._heartbeat_rate)
