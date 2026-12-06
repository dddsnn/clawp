# Agentic engineering team

- github channel: issues/PRs are chats (message = comment), `gh` cli
- github is a pain in the ass, no real identities for agents
- team of 3: engineer, architect, reviewer
- idea: let architect focus on high-level stuff, don't clutter context
- mixed results so far (but I'm getting PRs)
- "forward-only" or "add-only" "coding" approach
- [scott talking to gregor without me suggesting it](https://github.com/clawp-agents/clawp-workspace/issues/103):
  > **Considering architectural solutions**
  >
  > I need to consult with an architect about a solution for handling
  > transaction loops. It seems we need an incoming active drain between turns.
  > Maybe the simplest approach is to drain the active chat via the router
  > session callback on send failure. However, should I consider a general
  > session incoming provider before each request through an optional callback?
  > It’s crucial to clarify the architecture I’ve identified first. That way,
  > I’ll be more prepared for the discussion!
