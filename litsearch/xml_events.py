"""Consume already checked XML text without a second document-sized character buffer."""
from xml.etree import ElementTree as ET


_CHUNK = 16 * 1024


def iter_xml_events(text: str, *, events: tuple[str, ...]):
    """Drain each block before feeding the next. Finalize even when the last tag looked complete."""
    parser = ET.XMLPullParser(events=events)
    for start in range(0, len(text), _CHUNK):
        parser.feed(text[start:start + _CHUNK])
        yield from parser.read_events()
    parser.close()
    yield from parser.read_events()
