"""Extract plain text in the agent, isolated from the Slack service and its credentials."""
from io import BytesIO
import os
import re
import resource
import sys
import xml.etree.ElementTree as ET
from zipfile import ZipFile


def xml(archive, name):
    entry = archive.getinfo(name)
    if entry.file_size > 16 * 1024 * 1024:
        raise ValueError('Document part too large')
    data = archive.read(entry)
    if b'<!DOCTYPE' in data or b'<!ENTITY' in data:
        raise ValueError('Unsupported document type')
    return ET.fromstring(data)


def paragraphs(root):
    for paragraph in root.iterfind('.//{*}p'):
        yield ''.join(paragraph.itertext())


def spreadsheet(archive, names):
    strings = []
    if 'xl/sharedStrings.xml' in names:
        strings = [''.join(item.itertext()) for item in xml(archive, 'xl/sharedStrings.xml')]
    for name in numbered(names, r'xl/worksheets/sheet(\d+)\.xml'):
        yield name.rsplit('/', 1)[1][:-4]
        for row in xml(archive, name).iterfind('.//{*}row'):
            cells = []
            for cell in row.iterfind('{*}c'):
                value = cell.findtext('{*}v', '')
                if cell.get('t') == 's':
                    value = strings[int(value)]
                elif cell.get('t') == 'inlineStr':
                    value = ''.join(cell.itertext())
                cells.append(f"{cell.get('r', '')}={value}")
            yield '\t'.join(cells)


def numbered(names, pattern):
    parts = [(int(m.group(1)), name) for name in names if (m := re.fullmatch(pattern, name))]
    return [name for _, name in sorted(parts)]


def office(archive):
    names = set(archive.namelist())
    if 'word/document.xml' in names:
        yield from paragraphs(xml(archive, 'word/document.xml'))
    elif 'xl/workbook.xml' in names:
        yield from spreadsheet(archive, names)
    elif 'ppt/presentation.xml' in names:
        for name in numbered(names, r'ppt/slides/slide(\d+)\.xml'):
            yield name.rsplit('/', 1)[1][:-4]
            yield from paragraphs(xml(archive, name))
    elif 'content.xml' in names:
        yield from paragraphs(xml(archive, 'content.xml'))


if __name__ == '__main__':
    # The caller captures stdout in a temporary file. Bound CPU, memory and expansion.
    for kind, limit in [(resource.RLIMIT_CPU, 8), (resource.RLIMIT_AS, 384 * 1024 * 1024),
                        (resource.RLIMIT_FSIZE, 8 * 1024 * 1024)]:
        resource.setrlimit(kind, (limit, limit))
    if sys.argv[1] == 'pdf':
        os.execlp('pdftotext', 'pdftotext', '-enc', 'UTF-8', '-', '-')
    with ZipFile(BytesIO(sys.stdin.buffer.read())) as archive:
        for line in office(archive):
            if line.strip():
                print(line)
