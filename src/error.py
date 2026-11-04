class Missing(Exception):
    def __init__(self, msg:str):
        self.msg = msg

class Duplicate(Exception):
    def __init__(self, msg:str):
        self.msg = msg

class IDMisMatch(Exception):
    def __init__(self, msg:str):
        self.msg = msg

class PlanningFailed(RuntimeError):
    """No attempt produced a plan that can be written. The message is for
    the user: what got in the way, or what to try instead."""


class Overlap(Exception):
    def __init__(self, msg:str):
        self.msg = msg