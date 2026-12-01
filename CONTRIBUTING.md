# Contributing to Ergon

Open an [issue](https://github.com/ZisIsNotZis/ergon/issues) for a bug or to discuss a larger change. Include the release, operating system, steps, and what you expected. Use synthetic data when sharing examples.

On Linux, follow the README quickstart from a clone. Run the tests before opening a pull request.

```bash
.venv/bin/python -m unittest discover -s tests
```

Git and bubblewrap enable the workspace runtime tests. Install Chromium and agent-browser to exercise browser rehearsals. See [DESIGN.md](DESIGN.md) for product boundaries. Report vulnerabilities through [the private reporting route](SECURITY.md).
