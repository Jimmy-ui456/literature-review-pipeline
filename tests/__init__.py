"""Tests for the refactored literature pipeline."""
from contextlib import ExitStack


def enter_context(case, manager):
    """Enter one fixture and clean it up in unittest order, including on Python 3.10."""
    stack = ExitStack()
    value = stack.enter_context(manager)
    case.addCleanup(stack.close)
    return value
