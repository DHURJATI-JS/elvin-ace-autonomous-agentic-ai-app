---json
{
  "schema_version": "1.0",
  "name": "model-delegation",
  "version": "1.1.0",
  "title": "Delegate to other AI models",
  "summary": "Hands a task to another AI model or agent you registered (Codex, Gemini, a local llama, Claude Code...) and brings its answer back into the chat.",
  "description": "Elvin can command other AI models and agents that you register under Settings, AI models the assistant can command: API models (any OpenAI-compatible URL such as Ollama, LM Studio or OpenAI, or Anthropic), command-line agents run on a paired device (Claude Code, Codex CLI, Gemini CLI, Ollama) and desktop chat apps. Use it for requests like 'ask Codex to refactor the parser', 'have the local llama summarise this' or 'compare your answer with Gemini'. The list of models is never fixed in this skill: models.list reads what you registered, with what each one is good at and where it runs. A local API model answers at once; a cloud API, a CLI on a device and a desktop app first ask for your approval and show the exact prompt that would be sent.",
  "category": "meta",
  "builtin": true,
  "permanent": true,
  "author": "Elvin Ace",
  "triggers": {
    "keywords": [
      "codex",
      "gemini",
      "ollama",
      "local llama",
      "claude code",
      "chatgpt",
      "deepseek",
      "lm studio",
      "another model",
      "other model",
      "another ai",
      "second opinion",
      "delegate",
      "ai models"
    ],
    "patterns": [
      "\\b(?:ask|tell|have|get|let|use|instruct|consult)\\s+(?:the\\s+|my\\s+)?(?:codex|gemini|claude\\s+code|ollama|(?:local\\s+)?llama|chatgpt|gpt|mistral|deepseek|qwen)\\b",
      "\\b(?:send|delegate|pass)\\s+(?:this|it|that)\\s+to\\s+(?:the\\s+|my\\s+)?(?:codex|gemini|claude|ollama|llama|chatgpt|gpt|another\\s+(?:ai|model))\\b",
      "\\b(?:ask|use|consult)\\s+(?:another|the\\s+other|a\\s+different)\\s+(?:ai|model)\\b",
      "\\bcompare\\b.{0,40}\\b(?:with|to|against)\\s+(?:codex|gemini|claude|ollama|llama|gpt|chatgpt|mistral|deepseek|qwen)\\b",
      "\\b(?:which|what)\\s+(?:other\\s+)?(?:ai\\s+)?(?:models|agents)\\b.{0,40}\\b(?:command|use|ask|registered|available)\\b"
    ],
    "intents": []
  },
  "routing": {
    "intents": [
      {
        "intent": "delegate",
        "about": "giving a task to another AI model the user registered",
        "rank": 410,
        "patterns": [
          "\\b(?:ask|tell|have|get|let|use|make|instruct|consult|query|command|send\\s+(?:this|it|that)\\s+to|delegate\\s+(?:this\\s+|it\\s+|that\\s+)?to|pass\\s+(?:this|it|that)\\s+to)\\s+(?:the\\s+|my\\s+)?(?<![\\w])<<@ai_models>>(?![\\w])",
          "\\bcompare\\b[\\s\\S]{0,60}\\b(?:with|to|against)\\s+(?:the\\s+|my\\s+)?(?<![\\w])<<@ai_models>>(?![\\w])",
          "\\b(?:using|via|through|with)\\s+(?:the\\s+|my\\s+)?(?<![\\w])<<@ai_models>>(?![\\w])\\s*[.!?]*$",
          "\\b(?:which|what)\\b[\\s\\S]{0,24}\\b(?:ai\\s+)?(?:models|agents)\\b[\\s\\S]{0,30}\\b(?:can|do|could)\\s+you\\s+(?:command|use|ask|delegate\\s+to|control)\\b"
        ],
        "examples": ["ask the local llama to write a haiku"],
        "tools": ["models.ask", "models.list"],
        "request": "always"
      }
    ],
    "labels": {"models.ask": "Asking {name}…", "models.list": "Checking which AI models are registered…"},
    "phrases": {
      "lead": "^\\s*(?:hey\\s+elvin[,!:]?\\s+)?(?:please\\s+)?(?:(?:can|could|would|will)\\s+you\\s+)?(?:please\\s+)?(?:ask|tell|have|get|let|use|make|instruct|consult|query|command|send\\s+(?:this|it|that)\\s+to|delegate\\s+(?:this\\s+|it\\s+|that\\s+)?to|pass\\s+(?:this|it|that)\\s+to)\\s+(?:the\\s+|my\\s+)?",
      "list": "\\b(?:which|what|list|show)\\b.{0,30}\\b(?:ai\\s+)?(?:models|agents)\\b",
      "compare": "\\bcompare\\b"
    }
  },
  "inputs": {
    "type": "object",
    "properties": {
      "model": {
        "type": "string",
        "description": "Registered name or alias of the model to ask (codex, gemini, local llama...)",
        "minLength": 1,
        "maxLength": 60
      },
      "prompt": {
        "type": "string",
        "description": "The task to hand over, self-contained (the other model cannot see this chat)",
        "minLength": 1,
        "maxLength": 8000
      },
      "folder": {
        "type": "string",
        "description": "CLI models only: working folder inside the model's allowed folder",
        "minLength": 1,
        "maxLength": 400
      }
    },
    "required": [],
    "additionalProperties": false
  },
  "outputs": {
    "type": "object",
    "properties": {
      "answer": {
        "type": "string",
        "description": "What the other model answered (capped), with a log of the steps"
      }
    },
    "required": [],
    "additionalProperties": false
  },
  "tools": [
    "models.list",
    "models.ask"
  ],
  "procedure": [
    {
      "id": "list",
      "title": "See which AI models are registered and what they are good at",
      "tool": "models.list",
      "args": {},
      "on_fail": "skip",
      "confirm": false
    },
    {
      "id": "ask",
      "title": "Send the task to the chosen model (cloud, CLI and app models ask first)",
      "tool": "models.ask",
      "args": {
        "name": "{{input.model}}",
        "prompt": "{{input.prompt}}"
      },
      "on_fail": "abort",
      "confirm": false,
      "when": {
        "var": "input.prompt",
        "op": "truthy"
      }
    }
  ],
  "handler": "builtin:model-delegation",
  "safety": {
    "risk": "medium",
    "confirm_actions": [],
    "requires_password": false,
    "boundaries": [
      "Only models you registered in Settings can be asked; nothing is registered by default.",
      "Prompts to a cloud API, a CLI on a device or a desktop app are sent only after your approval, which shows the exact prompt.",
      "Local API models (localhost or your LAN) answer without a dialog: the prompt stays on your network.",
      "CLI models run without a shell, with the prompt as one argument, inside their allowed folder and the device's own policy.",
      "API keys are stored encrypted and are never shown again or sent anywhere but to that model's own address.",
      "Answers are capped in length and time; the full log is shown under the reply."
    ],
    "network": "internet"
  },
  "limits": {
    "max_runtime_s": 900,
    "max_steps": 2,
    "max_calls_per_hour": 60
  },
  "compatibility": {
    "min_app_version": "1.0.0",
    "requires_features": [],
    "platforms": [
      "any"
    ]
  },
  "examples": [
    {
      "prompt": "Ask Codex to add type hints to utils.py",
      "expected": "Asks for approval with the exact prompt, then runs Codex on the device and posts its output",
      "inputs": {
        "model": "codex",
        "prompt": "add type hints to utils.py"
      }
    },
    {
      "prompt": "Have the local llama summarise these meeting notes: we agreed to ship on Friday",
      "expected": "Sends the notes to the local model at once and shows its summary",
      "inputs": {
        "model": "local llama",
        "prompt": "summarise these meeting notes: we agreed to ship on Friday"
      }
    },
    {
      "prompt": "Which other AI models can you command?",
      "expected": "Lists the registered models, what each is good at and whether it asks first",
      "inputs": {}
    }
  ],
  "disclaimer": "Other AI models have their own terms, costs and mistakes: check their answers, and remember a cloud provider receives the prompts you approve."
}
---
# Delegate to other AI models

## What it is

Elvin can hand a task to another AI model or agent that you registered under Settings, AI models the assistant can command. There are three kinds:

- **API models**: any OpenAI-compatible URL (Ollama, LM Studio, OpenAI, OpenRouter, Groq...) or Anthropic. Local ones run on this PC or your LAN; cloud ones are on the internet.
- **CLI agents** on a paired device: Claude Code, Codex CLI, Gemini CLI or Ollama, run in their allowed folder.
- **Desktop chat apps**, driven through their window.

## When to use

- "Ask Codex to refactor the parser in my api project"
- "Have the local llama summarise this article"
- "Compare your answer with Gemini"
- "Which other AI models can you command?"

## How to use

Name the model (its name or one of its aliases) and say what it should do. The skill finds the model with models.list, then sends the task with models.ask. Write the task so it stands on its own: the other model cannot read this chat. For a CLI agent you can name a working folder inside its allowed folder.

## Safety & limits

- Nothing is registered by default; you add models in Settings (quick-add presets help).
- A local API model answers at once. A cloud API, a CLI on a device and a desktop app ask for your approval first, and the dialog shows the exact prompt.
- CLI agents never run through a shell: the prompt is one argument (or stdin), so quotes and command separators stay text.
- API keys are encrypted at rest and never shown again.
- Prompt length, answer length and time are capped (LIMIT_AI_MODEL_PROMPT_CHARS, LIMIT_AI_MODEL_REPLY_CHARS, the model's timeout).

## Examples

- "Ask Codex to add type hints to utils.py" → approval with the prompt → Codex runs on the device → its output in the chat
- "Have the local llama summarise these notes: …" → the local model's summary, no dialog
- "Which AI models can you command?" → the registered models and what each one is good at
