"""Correlator that attributes Tetragon process events to Inspect samples and tool calls.

The attribution is a pure function of Tetragon events, exec registrations and
container labels, so the offline command and a live correlator share it.
"""
