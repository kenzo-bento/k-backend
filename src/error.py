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

class ClarificationNeeded(Exception):
    """K. needs the user's answer before it can plan the request.

    ``clarification`` is a schemas.characterized_request.Clarification;
    ``original_prompt`` is the request it is about. Nothing was saved.
    """
    def __init__(self, clarification, original_prompt: str):
        super().__init__(clarification.question)
        self.clarification = clarification
        self.original_prompt = original_prompt


class Answered(Exception):
    """K. replied without planning anything: an answer to a question about
    the schedule (``kind="answer"``) or the end of a conversation
    (``kind="dismiss"``). Only for spoken requests. Nothing was saved."""
    def __init__(self, speech: str, kind: str = "answer"):
        super().__init__(speech)
        self.speech = speech
        self.kind = kind


class IncorrectPassword(Exception):
    """A password the user gave to confirm a sensitive action was wrong."""
