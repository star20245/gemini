"""Scripted native model turns for deterministic agent tests."""
import json
from itertools import count

from case_builder.model.provider import IModelProvider, ToolCall, TurnResponse


_call_ids = count(1)


def tool_turn(calls, thought=""):
    items = [ToolCall(id=f"call_{next(_call_ids)}", name=name, arguments=args) for name, args in calls]
    message = {
        "role": "assistant",
        "content": thought,
        "tool_calls": [
            {"id": item.id, "type": "function", "function": {
                "name": item.name, "arguments": json.dumps(item.arguments, ensure_ascii=False),
            }}
            for item in items
        ],
    }
    return TurnResponse(tool_calls=items, raw_assistant_msg=message, content=thought)


class ScriptedProvider(IModelProvider):
    def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                  reasoning_effort=None, *, response_schema=None):
        history = "\n".join(f"{m.get('name', '')} {m.get('content') or ''}".strip() for m in messages[1:])
        result = self.reply(messages[0]["content"], history, reasoning_effort=reasoning_effort)
        if isinstance(result, TurnResponse):
            return result
        content = json.dumps(result, ensure_ascii=False)
        return TurnResponse(content=content, parsed_dict=result, raw_assistant_msg={"role": "assistant", "content": content})
