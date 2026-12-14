---
name: clean-code-habits
description: Habits for an autonomous agent that writes or edits code, so the result is easy for the next person to read and change. Use whenever you write, edit or review code.
---

# Writing clean code as an autonomous agent

Code is read far more often than it is written. These habits make your changes easy to follow. They are not about
writing more: finish the task you were given, as well as you can, in code a teammate would be glad to inherit.

## 1. Name things for what they mean

Pick names that say what a value holds or what a function does, in the words the project already uses. Short is fine
when the meaning is plain; a vague name is never fine. When a name stops fitting after a change, rename it in the
same change rather than leaving a note, so the next reader does not have to work out what it used to mean.
Example: a variable holding unpaid invoices is called unpaid_invoices, not data2 or tmp.

## 2. Keep functions small and single-minded

A function should do one thing and be readable in one screen. When it grows a second job, split it and give each
part a clear name. Fewer branches inside one function make it easier to test.
Example: a function that parses a report and also emails it becomes parse_report and send_report.

## 3. Comment the why, not the what

The code already says what it does. Comments are for the reason behind a choice that would surprise a reader, a
workaround for a known bug, or a link to the ticket that explains it.
Example: "Rounded half up because the billing team reconciles to the cent" earns its place; "add one to x" does not.

## 4. Match the project's style

Follow the formatting, naming and layout the codebase already uses, even where you would choose differently. A
consistent file is easier to read than a mix of two good styles. Run the formatter the project uses.
Example: the project uses four spaces and double quotes, so your new file does too.

## 5. Write a test for the change

Each behaviour you add or fix gets a test that would fail without your change. Name the test after the behaviour,
keep it short, and make its failure message point at the cause.
Example: test_total_rounds_half_up fails with the expected and actual totals side by side.

## 6. Prefer the plain solution

Reach for the simplest code that does the job well: the standard library before a new dependency, a loop before a
clever one-liner, a small function before a framework. Plain code is cheaper to change later.
Example: counting words with a dictionary and a loop rather than adding a text-analysis package.

## 7. Leave a clear trail

Make small commits with messages that say what changed and why, and keep unrelated edits apart. Your summary of the
work lists the files you touched and anything a reviewer should look at first.
Example: "Round totals half up in report.py; added test_total_rounds_half_up. The old helper is now unused."
