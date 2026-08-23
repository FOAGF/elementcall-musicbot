import unittest
import json
from core.ecmbot_config import  ECMBotConfig


class ECMbotConfigTest(unittest.TestCase):
    def setUp(self):
        self.path = "./test_config.json"
        with open(self.path, "r") as f:
            self.sample = json.load(f)

    def test1(self):
        _bot = ECMBotConfig(config_path=self.path)
        self.assertEqual(_bot.livekit_url, self.sample["basic"]["livekit_url"])
        self.assertEqual(_bot.base_url, self.sample["basic"]["base_url"])
        self.assertEqual(_bot.rtc_url, self.sample["basic"]["rtc_url"])
        self.assertEqual(_bot.server_name, self.sample["basic"]["server_name"])
        self.assertEqual(_bot.bot_id, self.sample["basic"]["bot_id"])
        self.assertEqual(_bot.device_id, self.sample["basic"]["device_id"])
        self.assertEqual(_bot.access_token, self.sample["basic"]["access_token"])

    def test2(self):
        _bot = ECMBotConfig(config_path=self.path, livekit_url="http://example.com/livekit",
                            base_url="http://example.com/base", rtc_url="http://example.com/rtc",
                            server_name="TestServer", bot_id="test_bot", device_id="test_device",
                            access_token="test_token")
        self.assertEqual(_bot.livekit_url, "http://example.com/livekit")
        self.assertEqual(_bot.base_url, "http://example.com/base")
        self.assertEqual(_bot.rtc_url, "http://example.com/rtc")
        self.assertEqual(_bot.server_name, "TestServer")
        self.assertEqual(_bot.bot_id, "test_bot")
        self.assertEqual(_bot.device_id, "test_device")
        self.assertEqual(_bot.access_token, "test_token")

    def test_missing_fields(self):
        with self.assertRaises(ValueError):
            ECMBotConfig(config_path=self.path, livekit_url=None)
if __name__ == '__main__':

    unittest.main()
