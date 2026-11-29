# Contributing

Thanks for looking. This is a small project and I read every issue.

## Run the tests

```bash
python3 -m unittest discover -s tests -v
```

The suite needs only Python 3.9+ and git. It uses fake agents, so it does not
call any real CLI or spend any quota.

## Adding an agent

1. Write an adapter in `scripts/bridge.py`: a function that takes
   `(prompt, cwd, mode)` and returns `(argv, extra_env)`. `mode` is `"review"`
   or `"delegate"`. In review mode, use the CLI's read-only or plan flag if it
   has one.
2. Add a row to `BACKENDS` with the model family, the adapter, whether runs
   must be serialised, and `False` for "tested".
3. If the CLI has no read-only mode, add the name to `NEEDS_OS_SANDBOX`.
4. Run a real `review` and a real `delegate` against a throwaway repository.
   Set "tested" to `True` only after both worked, and update the table in the
   README.

## Pull requests

- Keep the tool one file with no dependencies.
- Add or update a test for any change in behaviour.
- Say what you ran and what you did not. "Not tested on Linux" is a useful
  sentence.
- If an agent wrote the change, read the whole diff yourself first and say in
  the description what you checked.
