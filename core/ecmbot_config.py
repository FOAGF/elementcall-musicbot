import dataclasses
from dataclasses import dataclass, field
import json
import string
import random
from peewee import (
    Model, 
    SqliteDatabase, 
    CharField
)
ECMDB_PATH = "ecm_database.db"
ecm_db = SqliteDatabase(ECMDB_PATH)

@dataclass
class ECMBotStaticConfig:
    """
    Static configuration for the ECM bot.
    """
    livekit_url: str = None
    base_url: str = None
    rtc_url: str = None
    server_name: str = None
    bot_id: str = None
    pwd: str = None
    database: str = None
    # Watched rooms. Consumed as a JSON array of room ids (ecmbot_client
    # json.dumps/json.loads it). Empty list = no rooms watched.
    default_watch_room: list[str] = field(default_factory=list)
    # Users granted admin level 2 on first run. Empty list = no default admins.
    default_admin_user: list[str] = field(default_factory=list)
    # Per-plugin settings loaded from the config file's "plugins" section,
    # keyed by plugin class name, e.g.
    #   {"ECMBotNeteaseCommandPlugin": {"enable": true, "API_URL": "...", "DEFAULT_REAL_IP": "..."}}
    plugins: dict = None

    def __init__(self, config_path: str = None):
        # The dataclass-generated __init__ is bypassed (custom __init__ below),
        # so apply default_factory defaults manually before loading config.
        for f in dataclasses.fields(ECMBotStaticConfig):
            if f.default_factory is not dataclasses.MISSING:
                setattr(self, f.name, f.default_factory())
            elif f.default is not dataclasses.MISSING:
                setattr(self, f.name, f.default)
        # Load static config into the class
        plugins = {}
        if config_path:
            with open(config_path, "r") as f:
                config = json.load(f)
                for key, value in config.get("server").items():
                    if key in ECMBotStaticConfig.__dataclass_fields__:
                        setattr(self, key, value)
                for key, value in config.get("bot").items():
                    if key in ECMBotStaticConfig.__dataclass_fields__:
                        setattr(self, key, value)
                # Empty dict when the config has no "plugins" section, so
                # existing configs keep working and validation passes.
                plugins = config.get("plugins", {}) or {}
        self.plugins = plugins

        for field in dataclasses.fields(ECMBotStaticConfig):
            value = getattr(self, field.name)
            if value is None or value == "":
                raise ValueError(f"Missing required config field: {field.name}")
            # default_watch_room / default_admin_user are consumed as lists
            # (json round-trip in ecmbot_client, iteration in ecmbot_command), so
            # enforce the shape here: a bare string, a non-string value, or a
            # list containing an empty string (as shipped in older templates)
            # would otherwise pass the check above and silently misbehave.
            if field.name in ("default_watch_room", "default_admin_user"):
                if not isinstance(value, list) or not all(
                    isinstance(item, str) and item.strip() for item in value
                ):
                    raise ValueError(
                        f"Config field {field.name} must be a list of non-empty strings"
                    )

class ECMBotRuntimeConfigModel(Model):
    """
    Runtime configuration sqlite model for the ECM bot.
    """
    device_id = CharField(primary_key=True)
    bot_id = CharField()
    access_token = CharField(null=True)
    pickle = CharField()
    recovery_key = CharField(null=True)
    watch_room = CharField(null=True)   

    class Meta:
        database = ecm_db

def generate_random_pickle_string(length: int = 50):
    """
    Generate pickle string if necessary.
    """
    print("Generating random pickle string.")
    chars = string.ascii_letters + string.digits
    return ''.join(random.choices(chars, k=length))


@dataclass
class ECMBotRuntimeConfig:
    """
    Runtime configuration for the ECM bot.
    """
    device_id: str = None
    access_token: str = None
    bot_id: str = None
    pickle: str = None
    recovery_key: str = None
    watch_room: str = None
    ecm_db.create_tables([ECMBotRuntimeConfigModel])
    
    def __getattribute__(self, name):
        """
        Get attribute with lazy loading from database.
        """
        self_fields = dataclasses.fields(ECMBotRuntimeConfig)
        # Skip all non-self attributes and bot_id becuase it should be set by the static config class
        if name != "bot_id" and any(name == field.name for field in self_fields):
            # If the attribute is None, do update from database to local variable
            if not object.__getattribute__(self, name):
                # Check if there is entry with the same device id
                # Hint: this shouldn't be called at this moment of comment
                # because the device_id should be set first
                config = ECMBotRuntimeConfigModel.get_or_none(device_id=object.__getattribute__(self, "device_id"))
                if not config:
                    # TODO: if we have multiple device ids for the same bot, the logic will need to be modified.
                    config = ECMBotRuntimeConfigModel.select().where(ECMBotRuntimeConfigModel.bot_id == object.__getattribute__(self, "bot_id")).first()
                if config:
                    object.__setattr__(self, "access_token", config.access_token)
                    object.__setattr__(self, "device_id", config.device_id)
                    object.__setattr__(self, "bot_id", config.bot_id)
                    object.__setattr__(self, "pickle", config.pickle)
                    object.__setattr__(self, "recovery_key", config.recovery_key)
                    object.__setattr__(self, "watch_room", config.watch_room)
            # print(f"Get attribute {name} with value {super().__getattribute__(name)}")
        return super().__getattribute__(name)
    
    def __setattr__(self, name, value):
        """
        Set attribute with lazy loading to database.
        """
        self_fields = dataclasses.fields(ECMBotRuntimeConfig)
        if name != "bot_id" and any(name == field.name for field in self_fields):
            # Get the object from database with the same device id
            conf = ECMBotRuntimeConfigModel.get_or_none(ECMBotRuntimeConfigModel.device_id == object.__getattribute__(self, "device_id"))
            # print(f"Setting {name} to {value}, conf is {conf}")
            if not conf:
                # Here is when a new object get created
                if name != "device_id":
                    raise ValueError("Config does not exist and device_id must be set first")
                else:
                    conf = ECMBotRuntimeConfigModel.create(device_id=value, pickle=generate_random_pickle_string(), bot_id=object.__getattribute__(self, "bot_id"))
                    object.__setattr__(self, name, value)
            else:
                # If the attribute is not None, do update from local variable to database
                # Device_id update should not take any effect after set
                if name != "device_id":
                    setattr(conf, name, value)
                    conf.save()
                    object.__setattr__(self, name, value)
        super().__setattr__(name, value)

@dataclass
class ECMBotConfig(ECMBotStaticConfig, ECMBotRuntimeConfig):
    """
    Combine static and runtime configuration for the ECM bot.
    """
    def __init__(self):
        pass
    def init_static(self, config_path: str = None):
        ECMBotStaticConfig.__init__(self, config_path=config_path)
