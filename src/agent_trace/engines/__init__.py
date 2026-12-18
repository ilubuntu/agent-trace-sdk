"""Built-in engine registry for the SDK, CLI and project relay."""
from .claude_code import ClaudeCode
from .codex import Codex
from .opencode import OpenCode

ENGINES = {adapter.engine: adapter for adapter in (OpenCode, Codex, ClaudeCode)}
AGENTS = tuple(ENGINES)
