# Working in this repo

## Merging

You are always free to merge your own pull requests into `main`. You don't need to ask first.

Before merging, check that the branch merges cleanly with the current `main` and that `python3 -m unittest discover -p 'test_*.py'` passes on the merged result. The hub runs Python 3.9. If anything fails, fix it before you merge.

## Operations

See [Claude inference credentials](README.md#claude-inference-credentials) for the subscription incident and the gateway verification procedure.

## Project notes

- [Diagnosing missing Claude models in T3 Code and refreshing the hub](README.md#claude-model-routing-in-t3-code)
- [Persistent mode in T3 Code and how to verify it](README.md#persistent-mode-in-t3-code)
