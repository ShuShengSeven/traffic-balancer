import os
import shutil
import sys
from itertools import zip_longest
from unicodedata import category, east_asian_width


def cell_width(character):
    if category(character) in {"Mn", "Me", "Cf"}:
        return 0
    return 2 if east_asian_width(character) in {"W", "F"} else 1


def text_width(text):
    return sum(map(cell_width, text))


def wrap_line(text, width):
    if text_width(text) <= width:
        return [text]
    rows = []
    start = used = 0
    for index, character in enumerate(text):
        size = cell_width(character)
        if used + size > width:
            rows.append(text[start:index].rstrip())
            start, used = index, 0
        used += size
    rows.append(text[start:].rstrip())
    return rows


def pad(text, width):
    return text + " " * (width - text_width(text))


def wrapped_rows(rows, width):
    for row in rows:
        for line in row.split("\n"):
            clean = "".join(character if character.isprintable() else " " for character in line)
            yield from wrap_line(clean, width)


class Terminal:
    def __init__(self):
        self.redraw = (
            sys.stdin.isatty() and sys.stdout.isatty()
            and os.environ.get("TERM", "dumb") not in {"", "dumb", "unknown"}
        )
        self.color = self.redraw and not os.environ.get("NO_COLOR")

    def style(self, text, code):
        return f"\x1b[{code}m{text}\x1b[0m" if self.color else text

    def start(self):
        if self.redraw:
            print("\x1b[2J\x1b[H", end="")
        else:
            print()
        return shutil.get_terminal_size((80, 24))

    def lines(self, rows, width):
        for line in wrapped_rows(rows, width - 2):
            print("  " + line)

    def notice(self, message, width, *, error=False):
        if message:
            color = "1;31" if error else "1;32"
            for line in wrapped_rows((message,), width - 2):
                print("  " + self.style(line, color))

    def page(self, title, rows=(), options=(), message="", *, error=False):
        size = self.start()
        width = max(4, min(size.columns, 100))
        for line in wrap_line(f"TrafficBalancer / {title}", width):
            print(self.style(line, "1;36"))
        print(self.style(("─" if self.redraw else "-") * width, "2"))
        self.lines(rows, width)
        if rows and options:
            print()
        self.lines(options, width)
        self.notice(message, width, error=error)

    def dashboard(self, *, context, timestamp, traffic, schedule, tasks, settings, updates, message, error):
        size = self.start()
        width = max(4, min(size.columns, 100))
        if self.redraw and width >= 80:
            self.frame(width, context, timestamp, traffic, schedule, tasks, settings)
        else:
            print(self.style("TrafficBalancer", "1;36"))
            self.lines([line for line in (context, timestamp) if line], width)
            for heading, rows in (("流量", traffic), ("定时与限速", schedule), ("任务", tasks), ("设置", settings)):
                print()
                print(self.style(heading, "1;36"))
                self.lines(rows, width)
        self.lines(updates, width)
        self.notice(message, width, error=error)
        self.lines(("0 退出   ·   回车刷新",), width)

    def frame(self, width, context, timestamp, traffic, schedule, tasks, settings):
        inner = width - 4
        left_width = (width - 7) // 2
        right_width = inner - left_width - 3

        def border(text):
            return self.style(text, "2")

        def header(left, right="", *, accent=False):
            padding = inner - text_width(left) - text_width(right)
            print(
                border("│ ") + self.style(left, "1;36" if accent else "0")
                + " " * padding + right + border(" │")
            )

        def divider(first, middle, last):
            print(border(first + "─" * (left_width + 2) + middle + "─" * (right_width + 2) + last))

        def columns(left_rows, right_rows, *, accent=False):
            for left, right in zip_longest(left_rows, right_rows, fillvalue=""):
                left_cell, right_cell = pad(left, left_width), pad(right, right_width)
                if accent:
                    left_cell, right_cell = self.style(left_cell, "1;36"), self.style(right_cell, "1;36")
                print(border("│ ") + left_cell + border(" │ ") + right_cell + border(" │"))

        def pairs(options, capacity):
            gap = capacity // 2
            return [pad(options[0], gap) + options[1], pad(options[2], gap) + options[3]]

        print(border("╭" + "─" * (width - 2) + "╮"))
        header("TrafficBalancer", context, accent=True)
        if timestamp:
            header(timestamp)
        divider("├", "┬", "┤")
        columns(["流量"], ["定时与限速"], accent=True)
        columns(wrapped_rows(traffic, left_width), wrapped_rows(schedule, right_width))
        divider("├", "┼", "┤")
        columns(["任务"], ["设置"], accent=True)
        columns(pairs(tasks, left_width), pairs(settings, right_width))
        divider("╰", "┴", "╯")
