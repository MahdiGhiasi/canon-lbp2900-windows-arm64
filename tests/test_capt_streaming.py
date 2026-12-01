# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the two CAPT transfer orders with a small simulated printer FIFO."""
from contextlib import closing
import importlib.util
import itertools
from pathlib import Path
import struct
import sys
import sysconfig
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from capt import Capt, packet


class Printer:
    def __init__(self, slots, previous=3, drain=True):
        self.slots = slots
        self.previous = previous
        self.decoding = self.received = self.output = previous
        self.drain = drain
        self.started = self.closed = False
        self.trace = []
        self.reply = None

    def send(self, data):
        command, size = struct.unpack_from('<HH', data)
        assert size == len(data)
        body = data[4:]
        if command == 0xD0A9:
            self.decoding = (self.previous + 1) & 0xFFFF
        elif command == 0xC0A0:
            assert self.slots > 0 and not self.closed, 'Buffer overrun or data after page end'
            self.slots -= 1
            self.trace.append(body)
        elif command == 0xC0A4:
            assert self.slots > 0 and not self.closed, 'Page end requires buffer space'
            self.closed = True
            self.received = self.decoding
            self.trace.append('end')
        elif command == 0xE0A7:
            assert not self.started and struct.unpack('<H', body) == (self.decoding,)
            self.started = True
            self.trace.append('start')
            self.reply = packet(command, b'\x00\x00')
        elif command == 0xA0A8:
            if self.started and self.drain:
                self.slots = min(15, self.slots + 1)
            if self.started and self.closed:
                self.output = self.decoding
            words = [0] * 18
            words[2] = 0xA0 | self.slots  # Only the low nibble carries slots.
            words[7:11] = [self.decoding, self.output, self.output, self.output]
            words[17] = self.received
            self.reply = packet(command, struct.pack('<18H', *words))
        elif command == 0xE1A1:
            self.reply = packet(command, b'\x00\x00')
        else:
            raise AssertionError(f'Unexpected command {command:04x}')

    def receive(self):
        assert self.reply is not None
        reply, self.reply = self.reply, None
        return reply


class StreamingTests(unittest.TestCase):
    def print_page(self, device):
        media = SimpleNamespace(code=2, stride=592, lines=6776, width=4960, height=7014, name='A4')
        driver = Capt(device)
        driver.job = 1
        driver.video_block_size = 3
        driver.print_page(media, [b'abcde', b'fgh'])

    def test_small_page_ends_before_start(self):
        device = Printer(5)
        self.print_page(device)
        self.assertEqual(device.trace, [b'abc', b'de', b'fgh', 'end', 'start'])

    def test_full_buffer_starts_engine_before_remaining_data(self):
        device = Printer(1, previous=65535)
        self.print_page(device)
        self.assertEqual(device.trace, [b'abc', 'start', b'de', b'fgh', 'end'])

    def test_final_chunk_can_fill_buffer(self):
        device = Printer(3)
        self.print_page(device)
        self.assertEqual(device.trace, [b'abc', b'de', b'fgh', 'start', 'end'])

    def test_stalled_buffer_times_out_without_more_writes(self):
        device = Printer(1, drain=False)
        with patch('capt.time.monotonic', side_effect=itertools.count()), patch('capt.time.sleep'):
            with self.assertRaisesRegex(TimeoutError, 'image buffer to drain'):
                self.print_page(device)
        self.assertEqual(device.trace, [b'abc', 'start'])

    def test_short_page_waits_for_current_decoder_before_start(self):
        class LaggingDecoder(Printer):
            polls_after_end = 0

            def send(self, data):
                command = struct.unpack_from('<H', data)[0]
                if command == 0xE0A7 and self.polls_after_end < 4:
                    raise AssertionError('StartPrint preceded decoder acknowledgement')
                super().send(data)
                if command == 0xA0A8 and self.closed and not self.started:
                    self.polls_after_end += 1
                    if self.polls_after_end < 4:
                        self.reply = bytearray(self.reply)
                        struct.pack_into('<H', self.reply, 4 + 14, self.previous)

        with patch('capt.time.sleep'):
            self.print_page(LaggingDecoder(5))

    def test_previous_sheet_ejecting_is_not_current_page_output(self):
        class LaggingOutput(Printer):
            polls_after_start = 0

            def send(self, data):
                command = struct.unpack_from('<H', data)[0]
                super().send(data)
                if command == 0xA0A8 and self.started and self.closed:
                    self.polls_after_start += 1
                    if self.polls_after_start < 4:
                        self.reply = bytearray(self.reply)
                        struct.pack_into('<H', self.reply, 4 + 18, self.previous)

        device = LaggingOutput(5, previous=3)
        device.output = 2
        with patch('capt.time.sleep'):
            self.print_page(device)
        self.assertGreaterEqual(device.polls_after_start, 4)

    def test_finished_page_can_close_with_empty_tray(self):
        driver = Capt(None)
        driver.job = 1
        state = SimpleNamespace(condition='no-paper', completed=7, out=7)
        with patch.object(driver, 'status', return_value=state), patch.object(driver, 'phase'), \
             patch.object(driver, 'exchange') as exchange, patch('capt.time.sleep', side_effect=AssertionError):
            driver.end(7)
        exchange.assert_called_once_with(0xE0A9, struct.pack('<H', 1))

    def test_decodes_distinct_engine_and_paper_conditions(self):
        cases = [(2, 0, 0x80, 0, 'not-ready'), (0x16, 0x40, 0, 0, 'no-paper'),
                 (0x16, 0x40, 0, 0x4000, 'cover-open'), (2, 0, 0, 0x0100, 'paper-jam'),
                 (2, 0, 0x80, 0x2000, 'no-cartridge'), (0, 0, 0x80, 0, 'online')]
        for flags, controller, paper, engine, expected in cases:
            with self.subTest(expected=expected):
                payload = bytearray(36)
                payload[0], payload[9], payload[10] = flags, controller, paper
                struct.pack_into('<H', payload, 12, engine)
                driver = Capt(None)
                with patch.object(driver, 'exchange', return_value=payload):
                    self.assertEqual(driver.status().condition, expected)

    def test_setup_waits_for_command_busy_while_running_page_can_advance(self):
        driver = Capt(None)
        busy = SimpleNamespace(condition='online', flags=0x04)
        idle = SimpleNamespace(condition='online', flags=0)
        with patch.object(driver, 'status', side_effect=[busy, idle, busy]), patch('capt.time.sleep'):
            self.assertIs(driver.ready(), idle)
            self.assertIs(driver.ready(during_page=True), busy)

    def test_mixed_pages_in_one_job(self):
        class DocumentPrinter(Printer):
            capacities = iter((6, 1, 4))

            def send(self, data):
                command = struct.unpack_from('<H', data)[0]
                if command == 0xD0A9:
                    self.previous = self.decoding
                    self.started = self.closed = False
                    self.slots = next(self.capacities)
                if command == 0xA1A1:
                    self.reply = packet(command, b'\x00' * 6 + struct.pack('<HH', 3, 64))
                elif command == 0xA2A0:
                    self.reply = packet(command, struct.pack('<HH', 0, 21))
                elif command in (0xA3A2, 0xE1A2, 0xE0A9):
                    self.reply = packet(command, b'\x00\x00')
                else:
                    super().send(data)

        device = DocumentPrinter(6, previous=65534)
        meta = SimpleNamespace(code=2, stride=592, lines=6776, width=4960, height=7014, name='A4')
        pages = [(meta, [b'abcde', b'fgh'])] * 3
        with patch('capt.time.sleep'):
            self.assertEqual(Capt(device).print_document(iter(pages)), 3)
        self.assertEqual(device.decoding, 1)
        self.assertEqual(device.trace, [b'abc', b'de', b'fgh', 'end', 'start',
                                       b'abc', 'start', b'de', b'fgh', 'end',
                                       b'abc', b'de', b'fgh', 'end', 'start'])


@unittest.skipUnless(sysconfig.get_platform() == 'win-arm64' and importlib.util.find_spec('PIL') and
                     importlib.util.find_spec('pypdfium2'), 'Requires the Windows ARM64 rendering runtime')
class RasterGeometryTests(unittest.TestCase):
    def test_letter_raster_with_non_square_pixels_preserves_sheet_shape(self):
        from pages import raster_images
        for width, height, xdpi, ydpi in [(255, 660, 30, 60), (660, 255, 60, 30), (255, 330, 30, 30)]:
            with self.subTest(width=width, height=height), tempfile.TemporaryDirectory() as temp:
                header = bytearray(1796)
                struct.pack_into('>II', header, 276, xdpi, ydpi)
                struct.pack_into('>II', header, 372, width, height)
                struct.pack_into('>5I', header, 384, 8, 8, width, 0, 18)
                runs = b''.join(bytes([min(256, height - y) - 1, 128]) for y in range(0, height, 256))
                path = Path(temp) / 'letter.pwg'
                path.write_bytes(b'RaS2' + header + runs)
                with closing(raster_images(path)) as frames:
                    media, image = next(frames)
                    with image:
                        self.assertEqual((media.name, image.size), ('Letter', (5100, 6600)))
                    self.assertIsNone(next(frames, None))


if __name__ == '__main__':
    unittest.main()
