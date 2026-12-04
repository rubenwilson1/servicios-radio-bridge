from enum import Enum, auto

class AudioOutputRoute(Enum):
    MASTER = 0
    MONITOR = 1

class PlayerTarget(Enum):
    MAIN = 0
    JINGLES = 1
    AUX = 2
    PFL = 3

class ActionDelivery(Enum):
    IMMEDIATE = auto()
    QUEUE_NEXT = auto()
    QUEUE_END = auto()

class ActionType(Enum):
    PLAY_AUDIO = auto()
    STOP_AUDIO = auto()
    TIME_ANNOUNCEMENT = auto()
    CLEAR_PLAYLIST = auto()
    DELETE_TRACK = auto()

class EventAction:
    def __init__(self, action_type=ActionType.PLAY_AUDIO, param=""):
        self.action_type = action_type
        self.param = param
