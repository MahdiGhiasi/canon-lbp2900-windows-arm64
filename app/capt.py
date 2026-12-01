"""Canon LBP2900 CAPT job and status protocol. SPDX-License-Identifier: GPL-3.0-or-later

Based on captdriver by Alexey Galakhov and contributors. The transaction order
and live extended status follow the LBP2900 work in suluoniu/captdriver-lbp2900.
Updated 2026-12-01 to stream large pages as the printer frees buffer space.
"""
from dataclasses import dataclass
from datetime import datetime
import logging
import struct
import time

log = logging.getLogger('canon')
DEVICE_MESSAGES = {
    'no-paper': ('media-empty-error', 'Load paper in the Canon printer and press its paper button.'),
    'not-ready': ('other-error', 'Waiting for the Canon printer to become ready.'),
    'cover-open': ('cover-open-error', 'Close the Canon printer cover.'),
    'paper-jam': ('media-jam-error', 'Clear the paper jam in the Canon printer.'),
    'no-cartridge': ('toner-empty-error', 'Insert the Canon toner cartridge and close the cover.'),
}


def packet(command, data=b''):
    return struct.pack('<HH', command, 4 + len(data)) + data


@dataclass(frozen=True)
class Status:
    flags: int
    engine: int
    decoding: int
    printing: int
    out: int
    completed: int
    received: int
    buffer_slots: int
    controller: int
    paper: int

    @property
    def condition(self):
        if self.engine & 0x4000:
            return 'cover-open'
        if self.engine & 0x0100:
            return 'paper-jam'
        if self.engine & 0x2000:
            return 'no-cartridge'
        if self.controller & 0x40 and self.paper == 0:
            return 'no-paper'
        if self.flags & 0x02 or self.controller & 0x40:
            return 'not-ready'
        return 'online'

    @property
    def accepts_image_data(self):
        return self.buffer_slots > 0 and not (self.flags & 0x08)


class Capt:
    def __init__(self, usb, report=lambda message: None):
        self.usb = usb
        self.report = report
        self.job = None
        self.last_status = None
        self.video_block_size = 0xFF00

    def exchange(self, cmd, data=b''):
        self.usb.send(packet(cmd, data))
        reply = self.usb.receive()
        if len(reply) < 6:
            raise OSError(f'Short CAPT response to {cmd:04X}.')
        echo, size = struct.unpack_from('<HH', reply)
        if echo != cmd or size < 6:
            raise OSError(f'Unexpected CAPT reply {echo:04X} to {cmd:04X}.')
        # Some CAPT firmware writes reply length in packed decimal.
        digits = format(size, '04x')
        bcd = int(digits) if digits.isdecimal() else -1
        while len(reply) != size:
            if len(reply) == bcd and len(reply) > 6:
                break
            if len(reply) > size:
                raise OSError('Oversized CAPT reply.')
            reply += self.usb.receive()
        return reply[4:]

    def status(self):
        data = self.exchange(0xA0A8)
        if len(data) < 36:
            raise OSError('Incomplete extended status from the Canon printer.')
        words = struct.unpack_from('<18H', data)
        state = Status(words[0], words[6], *words[7:11], words[17], data[4] & 0x0F, data[9], data[10])
        if state != self.last_status:
            log.debug('USB status %s', state)
            self.last_status = state
        return state

    def until(self, predicate, label, seconds=45, allow_timeout=False, interval=0.12,
              counter_confirmation=False):
        end = time.monotonic() + seconds
        attention_deadline = None
        last_condition = 'online'
        while True:
            state = self.status()
            if counter_confirmation and predicate(state):
                # The last sheet may already be out when the next feed stops.
                return state
            condition = state.condition
            if condition != 'online':
                message = DEVICE_MESSAGES[condition][1]
                if condition != last_condition:
                    self.report(message)
                if attention_deadline is None:
                    attention_deadline = time.monotonic() + 600
                if time.monotonic() >= attention_deadline:
                    raise TimeoutError(message)
            else:
                if attention_deadline is not None:
                    self.report('Printing')
                    end = time.monotonic() + seconds
                    attention_deadline = None
                if predicate(state):
                    return state
                if time.monotonic() >= end:
                    if allow_timeout:
                        return state
                    raise TimeoutError(f'The printer did not confirm {label}. Last status {state}.')
            last_condition = condition
            time.sleep(interval if attention_deadline is None else 0.12)

    def ready(self, *, during_page=False):
        # CMD_BUSY (0x04) also covers a running print engine. Command setup
        # waits for it, but a page already in the engine must keep advancing.
        mask = 0x80 if during_page else 0x84
        return self.until(lambda s: not (s.flags & mask), 'readiness')

    def phase(self, flag, page):
        now = datetime.now().astimezone()
        west = -int(now.utcoffset().total_seconds() / 60)
        payload = bytearray(72)
        struct.pack_into('<H', payload, 4, page)
        struct.pack_into('<BBHhhH6B', payload, 16, flag, 1, self.job,
                         west, west, now.year - 1900, now.month - 1, now.day,
                         now.hour, now.minute, now.second, 1)
        self.exchange(0xE1A1, payload)

    def begin(self):
        info = self.exchange(0xA1A1)
        if len(info) >= 8:
            block_size = struct.unpack_from('<H', info, 6)[0]
            if block_size:
                self.video_block_size = min(0xFF00, block_size)
        if len(info) >= 10:
            log.info('CAPT image block limit %s bytes, reported buffer %s bytes',
                     self.video_block_size, struct.unpack_from('<H', info, 8)[0] << 15)
        time.sleep(1)
        self.status()
        self.exchange(0xA3A2)
        result = self.exchange(0xA2A0, bytes.fromhex('00 00 1e 00 00 00 00 00'))
        self.job = struct.unpack_from('<H', result, 2)[0]
        self.exchange(0xE1A2, b'\x13' + bytes(15))
        self.ready()
        self.phase(1, 0)
        self.ready()
        log.info('Opened USB CAPT job %s', self.job)

    def wait_for_video_space(self, page, started):
        # A full FIFO cannot drain until the engine is printing. Start only
        # the page currently acknowledged by the decoder, exactly once.
        state = self.until(lambda s: s.accepts_image_data or
                           (not started and s.buffer_slots == 0 and s.decoding == page),
                           'space in the image buffer', interval=0.01)
        if state.accepts_image_data:
            return started
        self.exchange(0xE0A7, struct.pack('<H', page))
        log.info('Started printing page %s while uploading (image buffer full)', page)
        self.until(lambda s: s.accepts_image_data, 'the image buffer to drain', interval=0.01)
        return True

    def print_page(self, media, bands):
        base = self.status()
        if base.flags & 0x30:
            for cmd in (0xE0A3, 0xE0A2, 0xE0A4):
                self.exchange(cmd)
            self.ready()
            self.exchange(0xE0A5, bytes.fromhex('ee db ea ad') + bytes(12))
            self.ready()
        base = self.until(lambda s: not s.flags & 4, 'the previous printer command')
        page = (base.decoding + 1) & 0xFFFF
        params = bytearray.fromhex('00 00 30 2a 00 00 00 00 1c 1c 1c 1c 00 11 04 00 01 01 02 00 00 00')
        params[4] = media.code
        params += struct.pack('<6H', 120, 96, media.stride, media.lines, media.width, media.height)
        params += bytes.fromhex('00 00 01 00 00 00')
        self.usb.send(packet(0xD0A9, packet(0xD0A0, params) +
                             packet(0xD0A4, bytes.fromhex('01 04 01 01 00 f9 00 00')) +
                             packet(0xD0A1) + packet(0xD0A2)))
        started = False
        for band in bands:
            for pos in range(0, len(band), self.video_block_size):
                started = self.wait_for_video_space(page, started)
                self.usb.send(packet(0xC0A0, band[pos:pos + self.video_block_size]))
        # The last data block can fill the FIFO too. End-of-page needs space.
        started = self.wait_for_video_space(page, started)
        self.usb.send(packet(0xC0A4))
        self.until(lambda s: s.received == page and (started or s.decoding == page),
                   'receipt of the page', 20)
        self.phase(2, page)
        self.ready(during_page=True)
        if not started:
            self.exchange(0xE0A7, struct.pack('<H', page))
            self.ready(during_page=True)
        self.phase(6, page)
        log.info('Printer accepted page %s (%s, %s compressed bytes)', page,
                 media.name, sum(map(len, bands)))
        # Some firmware only updates the output counters after the end-of-job
        # handshake. Give the engine time, then check the hardware again in end().
        self.until(lambda s: s.out == page, 'page output', 14,
                   allow_timeout=True, counter_confirmation=True)
        return page

    def end(self, page):
        state = self.until(lambda s: s.completed == page, 'page completion', 4,
                           allow_timeout=True, counter_confirmation=True)
        self.phase(4, page)
        self.exchange(0xE0A9, struct.pack('<H', self.job))
        self.job = None
        if state.completed != page:
            state = self.until(lambda s: s.completed == page, 'the final page counter', 45,
                               counter_confirmation=True)
        log.info('Printer confirmed completion of page %s (output %s, completed %s)',
                 page, state.out, state.completed)

    def abort(self):
        if self.job is None:
            return
        try:
            state = self.status()
            self.exchange(0xE1A2, bytes(12))
            self.phase(4, state.completed)
            self.exchange(0xE0A9, struct.pack('<H', self.job))
        except OSError:
            log.exception('The printer could not acknowledge job cleanup')
        self.job = None

    def print_document(self, rendered_pages):
        page = None
        try:
            for index, (media, bands) in enumerate(rendered_pages, 1):
                if self.job is None:
                    self.begin()
                self.report(f'Printing page {index} on {media.name}')
                page = self.print_page(media, bands)
            if page is None:
                raise ValueError('No printable pages.')
            self.end(page)
            return index
        except BaseException:
            self.abort()
            raise
