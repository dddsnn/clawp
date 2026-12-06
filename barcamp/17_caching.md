# Caching

- conceptually: one token at a time, absurdly expensive and slow
- kv cache: maintain state of the network while reading
- much faster, but GBs of storage (anyone try to buy ram lately?)
- needs lots of storage, so providers only keep for short time
- don't disturb the prefix
- tool definitions part of the prefix
