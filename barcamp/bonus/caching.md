# Caching (plans and ideas)

- want as many cache hits as possible (5-10x cost)
- but tools part of prefix, may change
- when taking away tools, still define them to not invalidate the cache
- when we know the cache is invalidated anyway, use the opportunity to rewrite
- for compactions: additional cache marker after init messages
