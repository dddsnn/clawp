# Messages

The context window consists of

1. system prompt from the provider: out of our control (grok: "ok first of all,
   no illegal stuff")
2. tool definitions: created from the tools we give the provider
3. Any number of messages making up our chat:
   - system
   - developer
   - user
   - assistant
   - tool result
