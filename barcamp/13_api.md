# OpenAI API

- context is basically _just_ `list[str]`
- chat completion API `/chat/completions`

```
curl https://api.openai.com/v1/chat/completions \
  -d '{
    "model": "gpt-6.2-astra",
    "messages": [
      {
        "role": "developer",
        "content": "You are a helpful assistant."
      },
      {
        "role": "user",
        "content": "Hello!"
      }
    ],
    "tools": [
      "function": {
        "name": "add",
        "parameters": {
          "type": "object",
          "properties": {
              "a": {"type": "number"},
              "b": {"type": "number"},
          },
          "required": ["a", "b"],
        }
      }
    ]
  }'
```

- `/chat/completions` is stateless: can use a different model or different
  provider for next request
- OpenAI's `/responses`, `agents` can/must manage state for you
