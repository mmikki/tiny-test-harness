"""Reports drawn from journals.

The sequence diagram is part of the public API: its command, and the functions
that `sequence` lists. The other reports are experimental: they may change, or
go, in a minor release.

Each module has a command line, for example:

    python -m tiny_test_harness.reports.sequence harness.db t16 -o t16.html

The pages they write are self-contained HTML, so they can be attached to a
ticket or opened without a server.
"""
