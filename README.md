# momentum

Your [Momentum Grids](https://momentumgrids.com) focus timer, habits and tasks, in the terminal.

Start a timer for a tag, log today's habits, see your streaks and your whole
year, and check off tasks without leaving your editor. Everything syncs with
the iPhone app and the website: a timer you start here shows up on your phone,
and the other way round.

## Install

```sh
brew install gokdenizinan/tap/momentum
```

Works on macOS and Linux. It's one Python file with no dependencies; macOS's
built-in Python is enough. Homebrew also installs tab completion for zsh,
bash and fish.

## Sign in (once)

```sh
momentum login
```

You'll see a short code like `BCDF-GHJK`. Press Enter, and your browser opens
momentumgrids.com/cli (or open the link yourself). Sign in there if asked
(email, Apple or Google all work), type the code, check the device name, and
click **Approve**. Your terminal is signed in a few seconds later.

> Only approve a code you just got from your own terminal. If someone sends you
> a code, deny it — approving lets their computer into your account.

Prefer email and password? `momentum login --password`.

One sign-in lasts: the terminal stays signed in as long as you use it at least
once a year.

## The focus timer

Run `momentum` on its own for a calm, full-window focus clock:

```
  ╭──────────────────────────────────────────────────────────╮
  │ ■ Momentum                                    Sun 29 Nov │
  ╰──────────────────────────────────────────────────────────╯

                    ● FIN 401 · Problem set 4

      ██████    ██          ██    ██████        (the clock fills
          ██  ████    ██  ████    ██  ██         your window)
      ██████    ██          ██    ██  ██
      ██        ██    ██    ██    ██  ██
      ██████  ██████      ██████  ██████

      ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━──────  3:50 left
                    ● ● ◉ ○   round 3 of 4

                Today  1h 41m focused · 4 sessions

  space pause   s save   d discard   ? keys   q quit
```

| Key | What it does |
| --- | --- |
| t | Start a timer: type to find a tag, Enter, then minutes for a countdown (or Enter for none) |
| Space or p | Pause or resume |
| s | Save the timer and start a break: 5 minutes, 15 after round 4. Space starts the next round, d ends the break |
| d | Discard the timer (asks first) |
| n | Notifications on or off |
| r | Refresh |
| ? | All keys |
| q | Quit — your timer keeps running |

When a countdown or a break ends, you get a bell and, on a Mac, a notification
(`MOMENTUM_NOTIFY=0` turns it off). Habits, grids, focus history and tasks are
single commands (below).

## Single commands

```sh
momentum start "FIN 401"        # timer on a tag (part of the name is enough)
momentum start kairos -m 25     # 25-minute countdown
momentum status                 # what's running (add --watch for a live clock)
momentum stop                   # save the timer

momentum today                  # today's habits with history and streaks
momentum log reading            # mark a habit done
momentum log water +2           # add 2 to a number habit (-1 subtracts, 8 sets)
momentum undo water             # clear today's log
momentum grid reading           # last 16 weeks of one habit
momentum year reading           # the whole year (--year 2025 for another)

momentum week                   # focus time for the last 7 days
momentum export --days 30       # focus sessions as CSV (--output file.csv)

momentum tasks                  # Kairos tasks
momentum task add "Pay rent" --tomorrow
momentum task done rent

momentum --help                 # everything else
```

Most read commands take `--json` for scripts.

## In your prompt or tmux

`momentum prompt` prints a short status such as `● FIN 401 41:27 · 4/6`. It
reads a small cache and refreshes it at most once a minute, so it's fast and
never slows down or breaks your prompt.

```sh
# zsh (~/.zshrc)
setopt prompt_subst
RPROMPT='$(momentum prompt --color never)'
```

```toml
# Starship (~/.config/starship.toml): add ${custom.momentum} to your format
[custom.momentum]
command = "momentum prompt --color never"
when = "command -v momentum >/dev/null 2>&1"
format = "[$output]($style) "
style = "yellow"
```

```tmux
# tmux (~/.tmux.conf)
set -g status-right '#(momentum prompt --tmux --color always) | %H:%M'
```

## Colours

Colours follow your terminal's light or dark background automatically. Set
`MOMENTUM_THEME=light` or `dark` to choose, `NO_COLOR=1` or `--color never`
for none, and `MOMENTUM_ASCII=1` if your font lacks the symbols.

In Ghostty and other terminals whose terminfo can repeat characters, macOS's
older ncurses garbles repeated symbols, so the interactive view runs as
`xterm-256color` there (only for itself). `MOMENTUM_KEEP_TERM=1` keeps your
`TERM` unchanged.

## Privacy and security

- Signing in creates a separate session for this computer. It appears in
  **Settings → Signed-in devices** on momentumgrids.com, where you can sign it
  out at any time. `momentum logout` does the same from the terminal (running
  timers are kept).
- Your login is saved in `~/.config/momentum-grids/session.json`, readable only
  by your user account. It is never sent anywhere except momentumgrids.com.
  The prompt cache next to it holds only the running timer and today's count,
  never your login.
- Changing your password or signing out everywhere also signs out the terminal.

## Uninstall

```sh
momentum logout
brew uninstall momentum
rm -rf ~/.config/momentum-grids
```

## Help

Questions or problems: open an issue here, or contact us through
[momentumgrids.com](https://momentumgrids.com).
