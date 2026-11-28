# Contributing

Thanks for looking. This is a personal portfolio project, so the bar is a
little different from a typical open-source repo.

## How changes get in

- **Every change goes through a pull request and is merged by hand by the
  maintainer.** There is no auto-merge, no merge bot, and passing CI is never
  enough on its own.
- CI on pull requests from forks only runs after the maintainer approves it.
- The maintainer may close a pull request without merging, or reimplement the
  idea instead.

## What a good pull request looks like

- One rule or one change per pull request.
- New rules follow [docs/rule-format.md](docs/rule-format.md): a
  `true_positive` and a `benign` test at minimum, honest `known_gap` tests
  where you know the rule misses something.
- `python -m pytest -q` and `python -m dac lint` pass locally.

## Data rules (strict)

- Sample data is synthetic or from a public dataset (say which in
  `provenance`). Never paste logs from a real environment, even "sanitised".
- No real hostnames, usernames, IP addresses, tenant ids or credentials.
  Use documentation IP ranges (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24).
- No new attack or exploit code. Reference existing public tests (for example
  Atomic Red Team) instead.

## License

By contributing you agree that your contribution is licensed under the MIT
License in [LICENSE](LICENSE).
