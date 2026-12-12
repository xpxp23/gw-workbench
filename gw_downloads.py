"""Portable export names and the single-range download protocol."""
import re
import unicodedata
from collections import defaultdict
from pathlib import PurePosixPath


class RangeNotSatisfiable(ValueError):
    """A recognized byte range has no intersection with the resource."""


def byte_range(header, size):
    """Inclusive (first, last); None means respond with the complete file.

    Multipart ranges and unrecognized units are deliberately ignored. The RFC
    permits ignoring Range (RFC 9110 §14.2).
    """
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", (header or "").strip(), re.I)
    if not match or not any(match.groups()):
        return None
    first, last = match.groups()
    if not first:
        n = int(last)
        if not n or not size:
            raise RangeNotSatisfiable()
        return max(0, size - n), size - 1
    start = int(first)
    finish = int(last) if last else size - 1
    if start >= size or finish < start:
        raise RangeNotSatisfiable()
    return start, min(finish, size - 1)


class ZipNames:
    """Allocate distinct portable names, even for files with the same basename."""

    def __init__(self, sanitize):
        self.sanitize = sanitize
        self.used = defaultdict(set)
        self.folders = {}
        self.counters = defaultdict(lambda: 2)

    @staticmethod
    def _key(name):
        return unicodedata.normalize("NFC", name).casefold().rstrip(". ")

    def _reserve(self, parent, name, folder):
        name = self.sanitize(name)
        used = self.used[parent]
        key = self._key(name)
        if key not in used:
            used.add(key)
            return name
        suffix = "" if folder else PurePosixPath(name).suffix
        stem = name[:-len(suffix)] if suffix else name
        base_counter = (parent, key)
        while True:
            n = self.counters[base_counter]
            self.counters[base_counter] += 1
            # Reserve room for the numeric suffix even at a filesystem limit.
            # Prefix also prevents a truncating sanitizer from discarding it.
            candidate = self.sanitize(f"{n}_" + stem + suffix)
            k = self._key(candidate)
            if k not in used:
                used.add(k)
                return candidate

    def member(self, components):
        names = []
        for part in components[:-1]:
            parent = tuple(names)
            key = parent, part
            if key not in self.folders:
                self.folders[key] = self._reserve(parent, part, True)
            names.append(self.folders[key])
        names.append(self._reserve(tuple(names), components[-1], False))
        return "/".join(names)
