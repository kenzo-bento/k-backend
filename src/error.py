class Missing(Exception):
    def __init__(self, msg:str):
        self.msg = msg

class Duplicate(Exception):
    def __init__(self, msg:str):
        self.msg = msg

class IDMisMatch(Exception):
    def __init__(self, msg:str):
        self.msg = msg

class Overlap(Exception):
    def __init__(self, msg:str):
        self.msg = msg