import logging
from pathlib import Path
from typing import Optional

from utils.persist import atomic_write_json, read_json_safe


class RadioStore:
    def __init__(self, data_dir: str):
        self.data_file = Path(data_dir) / "radio.json"
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        self._load()

    def _load(self) -> None:
        # Relu à chaque accès : Radio et Music 2.0 ont chacun leur instance.
        self.data = read_json_safe(self.data_file)

    def _save(self) -> None:
        try:
            atomic_write_json(self.data_file, self.data)
        except Exception as e:
            logging.error("[RadioStore] Écriture échouée pour %s: %s", self.data_file, e)

    def set_radio_message(self, channel_id: int | str, message_id: int | str) -> None:
        self._load()
        self.data["message"] = {
            "channel_id": str(channel_id),
            "message_id": str(message_id),
        }
        self._save()

    def get_radio_message(self) -> Optional[dict]:
        self._load()
        return self.data.get("message")

    def clear_radio_message(self) -> None:
        self._load()
        self.data.pop("message", None)
        self._save()

    def set_music_message(self, channel_id: int | str, message_id: int | str) -> None:
        self._load()
        self.data["music_message"] = {
            "channel_id": str(channel_id),
            "message_id": str(message_id),
        }
        self._save()

    def get_music_message(self) -> Optional[dict]:
        self._load()
        return self.data.get("music_message")

    def clear_music_message(self) -> None:
        self._load()
        self.data.pop("music_message", None)
        self._save()
