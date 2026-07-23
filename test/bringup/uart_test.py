'''
uart_test.py

Bring-up test for the UART path of tt_um_uart_spi (see ../../src/uart_spi_top.sv
and ../../src/uart_rx_tx.sv), run on the RP2040 of the ttsky25a demoboard via
the ttboard SDK (see main.py / select_tile.py).

Relevant pinout (../../docs/info.yaml, ../../src/project.v):
    ui_in[1:0]  freq_control   -> UART baud rate select (see BAUD_FOR_FREQ_CONTROL)
    ui_in[2]    uart_rx_d_in   -> serial line INTO the ASIC's UART RX
    ui_in[3]    uart_tx_start  -> rising edge kicks off a UART transmit
    ui_in[4]    cs_bar         -> SPI chip select, unused here, held deasserted
    ui_in[5]    mosi           -> SPI data in, unused here, held low
    ui_in[6]    spi_start      -> SPI start, unused here, held low
    ui_in[7]    loopback       -> MUST be 1: uart_rx_tx.sv only ever loads the
                                   tx shift register from the last byte it
                                   received (always_latch on loopback), there
                                   is no separate tx-data input pin, so a
                                   transmit is only ever an echo of the last
                                   received byte.
    uo_out[0]   uart_tx_d_out  -> serial line OUT of the ASIC's UART TX
    uo_out[2]   uart_rx_valid  -> pulses high for one clk when a byte is received
    uo_out[3]   uart_tx_ready  -> high when the tx path is idle/ready

The RP2350 GPIOs wired to ui_in[2] / uo_out[0] are not guaranteed to land on
a matched hardware-UART pin pair, so TX/RX are bit-banged with two PIO state
machines instead of machine.UART (see previous_dev_projselect_plantoprog.pdf
for the background on why this was needed).

Usage (from the board's REPL, after main.py has booted):
    import uart_test
    uart_test.run_test()                 # default: 9600 baud, a handful of test bytes
    uart_test.run_test(freq_control=0b10) # 1,000,000 baud
    uart_test.run_all_bauds()             # sweep all 4 supported baud rates
'''

import time
import rp2
from machine import Pin
from ttboard.demoboard import DemoBoard

PROJECT_NAME = "tt_um_uart_spi"

# freq_control -> baud rate, valid only while the ASIC clock is 50MHz
# (src/uart_tx.sv / src/uart_rx.sv pulse_duration constants)
BAUD_FOR_FREQ_CONTROL = {
    0b00: 9600,
    0b01: 115200,
    0b10: 1000000,
    0b11: 4000000,
}


@rp2.asm_pio(sideset_init=rp2.PIO.OUT_HIGH, out_init=rp2.PIO.OUT_HIGH,
             out_shiftdir=rp2.PIO.SHIFT_RIGHT)
def _pio_uart_tx():
    pull()                          # block until a byte is pushed to the TX FIFO
    set(x, 7)          .side(0) [7] # assert start bit (low) for 8 cycles
    label("bitloop")
    out(pins, 1)             [6]    # shift out 1 data bit, wait 6 cycles
    jmp(x_dec, "bitloop")           # loop 8 times for 8 data bits
    nop()              .side(1) [6] # assert stop bit (high) for 8 cycles


@rp2.asm_pio(in_shiftdir=rp2.PIO.SHIFT_RIGHT, autopush=True, push_thresh=8)
def _pio_uart_rx():
    wait(0, pin, 0)                 # wait for start bit (line goes low)
    set(x, 7)               [10]    # preload bit counter, sample mid-bit
    label("bitloop")
    in_(pins, 1)                    # shift data bit into the ISR
    jmp(x_dec, "bitloop")   [6]     # loop 8 times, wait 6 cycles per loop


def select_project():
    tt = DemoBoard.get()
    project = getattr(tt.shuttle, PROJECT_NAME)
    project.enable()
    print(f"Success: '{PROJECT_NAME}' is now active and ready for testing.")
    return tt


class UartSpiTester:
    def __init__(self, tt, freq_control=0b00, tx_sm_id=0, rx_sm_id=1):
        self.tt = tt
        self.tx_sm_id = tx_sm_id
        self.rx_sm_id = rx_sm_id

        # static control bits: keep SPI side idle, loopback required (see header)
        tt.ui_in[4] = 1   # cs_bar deasserted
        tt.ui_in[5] = 0   # mosi idle
        tt.ui_in[6] = 0   # spi_start idle
        tt.ui_in[7] = 1   # loopback = 1
        tt.ui_in[3] = 0   # uart_tx_start idle (pulsed later)

        # tt.ui_in[2]/tt.uo_out[0] are bit-level Logic accessors (value only,
        # no raw pin). The actual machine.Pin lives on tt.pins.<name>.raw_pin.
        self.tx_pin = tt.pins.ui_in2.raw_pin    # RP2040 pin driving ASIC uart_rx_d_in
        self.rx_pin = tt.pins.uo_out0.raw_pin   # RP2040 pin reading ASIC uart_tx_d_out
        self.rx_pin.init(Pin.IN, Pin.PULL_UP)

        self.tx_sm = rp2.StateMachine(tx_sm_id, _pio_uart_tx,
                                       sideset_base=self.tx_pin, out_base=self.tx_pin)
        self.rx_sm = rp2.StateMachine(rx_sm_id, _pio_uart_rx,
                                       in_base=self.rx_pin, jmp_pin=self.rx_pin)

        self.set_baud(freq_control)

    def set_baud(self, freq_control):
        self.tx_sm.active(0)
        self.rx_sm.active(0)

        self.freq_control = freq_control
        self.baud = BAUD_FOR_FREQ_CONTROL[freq_control]

        self.tt.ui_in[1] = (freq_control >> 1) & 1
        self.tt.ui_in[0] = freq_control & 1

        pio_freq = 8 * self.baud
        self.tx_sm.init(_pio_uart_tx, freq=pio_freq,
                         sideset_base=self.tx_pin, out_base=self.tx_pin)
        self.rx_sm.init(_pio_uart_rx, freq=pio_freq,
                         in_base=self.rx_pin, jmp_pin=self.rx_pin)

        self.tx_sm.active(1)
        self.rx_sm.active(1)

    def send_byte(self, byte_val):
        self.tx_sm.put(byte_val)

    def read_byte(self, timeout_ms=200):
        deadline = time.ticks_add(time.ticks_ms(), timeout_ms)
        while self.rx_sm.rx_fifo() == 0:
            if time.ticks_diff(deadline, time.ticks_ms()) <= 0:
                return None
        # autopush + shift-right places the received byte in the top 8 bits
        return (self.rx_sm.get() >> 24) & 0xFF

    def pulse_tx_start(self):
        self.tt.ui_in[3] = 1
        self.tt.ui_in[3] = 0

    def _wait_bit(self, pin_index_getter, timeout_ms, want=True):
        deadline = time.ticks_add(time.ticks_ms(), timeout_ms)
        while bool(pin_index_getter()) != want:
            if time.ticks_diff(deadline, time.ticks_ms()) <= 0:
                return False
        return True

    def wait_rx_valid(self, timeout_ms=200):
        """uart_rx_valid (uo_out[2]) is a LATCH in uart_rx.sv - it's set in
        the Finish state but only ever cleared again on entry to Start_Read
        (i.e. when the *next* byte's start bit arrives). A plain level check
        would trivially "pass" on byte 2+ using the stale flag from byte 1.
        So: if it's already high, first wait for it to drop (confirms this
        send's start bit was seen and a new receive is in progress), then
        wait for it to rise again (confirms Finish was reached for *this*
        byte). If it's already low, just wait for the rise.
        """
        if self.tt.uo_out[2]:
            if not self._wait_bit(lambda: self.tt.uo_out[2], timeout_ms, want=False):
                return False
        return self._wait_bit(lambda: self.tt.uo_out[2], timeout_ms, want=True)

    def wait_tx_ready(self, timeout_ms=200):
        return self._wait_bit(lambda: self.tt.uo_out[3], timeout_ms, want=True)

    def sample_pin(self, pin, duration_us=None, interval_us=None):
        """Raw digital sample of a machine.Pin over a short window, bypassing
        the PIO decode entirely - use this to see if a line is toggling at
        all when the PIO-based read comes back empty."""
        if duration_us is None:
            duration_us = int(1_000_000 / self.baud) * 14  # ~14 bit periods
        if interval_us is None:
            interval_us = max(1, int(1_000_000 / self.baud) // 20)
        samples = []
        t_end = time.ticks_add(time.ticks_us(), duration_us)
        while time.ticks_diff(t_end, time.ticks_us()) > 0:
            samples.append(pin.value())
            time.sleep_us(interval_us)
        return samples

    def diagnose_echo(self, byte_val=0x55, timeout_ms=200):
        """Lower-level probe for the echo leg (uart_tx_start -> uo_out[0]).
        Reports whether uart_tx_ready reacts to the tx_start pulse at all,
        and raw-samples uo_out[0] independently of the rx_sm PIO decode, so
        a stuck/never-transmitting ASIC can be told apart from a broken PIO
        RX config."""
        if not self.wait_tx_ready(timeout_ms):
            print("uart_tx_ready was not high before sending - aborting probe")
            return None

        self.send_byte(byte_val)
        if not self.wait_rx_valid(timeout_ms):
            print("no uart_rx_valid pulse seen for the probe byte")
            return None
        print("uart_rx_valid pulsed OK, proceeding to probe the echo")

        ready_before = self.tt.uo_out[3]
        self.pulse_tx_start()
        time.sleep_us(20)
        ready_just_after = self.tt.uo_out[3]
        print(f"uart_tx_ready: before pulse={ready_before}, ~20us after pulse={ready_just_after}")
        if ready_before and not ready_just_after:
            print(" -> tx FSM left the ready/idle state: the pulse WAS recognized")
        elif ready_before and ready_just_after:
            print(" -> tx_ready never dropped: the ASIC never started a transmit "
                  "(check ui_in[3] wiring/pin mapping, or it finished faster than 20us)")

        samples = self.sample_pin(self.rx_pin)
        print(f"raw uo_out[0] samples ({len(samples)} pts): {samples}")
        if all(s == samples[0] for s in samples):
            print(f" -> line never toggled (stuck at {samples[0]}): nothing is being "
                  "driven onto uo_out[0], or it settled before/after this window")
        else:
            print(" -> line IS toggling - if read_byte() still returns None, the bug "
                  "is in the rx_sm PIO config/decode, not the ASIC")

        echoed = self.read_byte(timeout_ms)
        print(f"rx_sm decoded: {echoed}")
        return samples, echoed

    def loopback_roundtrip(self, byte_val, timeout_ms=200):
        """Send byte_val into the ASIC's UART RX, confirm uart_rx_valid
        pulses, trigger a transmit, and read back the echoed byte."""
        if not self.wait_tx_ready(timeout_ms):
            print(f"FAIL: 0x{byte_val:02X} - uart_tx_ready never asserted")
            return False

        self.send_byte(byte_val)

        if not self.wait_rx_valid(timeout_ms):
            print(f"FAIL: 0x{byte_val:02X} - no uart_rx_valid pulse seen")
            return False

        self.pulse_tx_start()
        echoed = self.read_byte(timeout_ms)
        if echoed is None:
            print(f"FAIL: 0x{byte_val:02X} - no data echoed back")
            return False

        ok = echoed == byte_val
        print(f"{'PASS' if ok else 'FAIL'}: sent 0x{byte_val:02X}, echoed 0x{echoed:02X}")
        return ok


DEFAULT_TEST_BYTES = [0x00, 0xFF, 0xA5, 0x5A, 0x37, 0x99, 0x01, 0xA5, 0xA5, 0xA5, 0xA5, 0xA5, 0xA5, 0xA5, 0xA5, 0xA5, 0xA5, 0xA5, 0xA5,0xA5,0xA5, 0xA5, 0xA5, 0xA5, 0xA5, 0xA5, 0xA5, 0xA5,0xA5,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7,
                      0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7, 0xA7]


def run_test(freq_control=0b01, test_bytes=None, tester=None):
    if tester is None:
        tt = select_project()
        tester = UartSpiTester(tt, freq_control=freq_control)
    else:
        tester.set_baud(freq_control)

    if test_bytes is None:
        test_bytes = DEFAULT_TEST_BYTES

    print(f"\nTesting UART loopback @ {tester.baud} baud (freq_control={freq_control:#04b})")
    results = [tester.loopback_roundtrip(b) for b in test_bytes]
    passed = sum(results)
    print(f"{passed}/{len(results)} bytes round-tripped correctly")
    return tester, results


def diagnose(freq_control=0b00, byte_val=0x55):
    tt = select_project()
    tester = UartSpiTester(tt, freq_control=freq_control)
    tester.diagnose_echo(byte_val)
    return tester


def run_all_bauds(test_bytes=None):
    tt = select_project()
    tester = UartSpiTester(tt, freq_control=0b00)
    summary = {}
    for freq_control in sorted(BAUD_FOR_FREQ_CONTROL):
        _, results = run_test(freq_control=freq_control, test_bytes=test_bytes, tester=tester)
        summary[BAUD_FOR_FREQ_CONTROL[freq_control]] = (sum(results), len(results))

    print("\n--- Summary ---")
    for baud, (passed, total) in summary.items():
        print(f"{baud:>9} baud: {passed}/{total} passed")
    return tester, summary


if __name__ == "__main__":
    run_test()
#     diagnose()
#     tt = select_project()
#     tt.uio_oe_pico.value = 0x02   # drive uio_in[1] from the RP2040
#     tt.ui_in[4] = 1               # cs_bar=1 (the enable level this RTL actually wants)
#     tt.uio_in[1] = 0
#     print("tx_done before:", tt.uo_out[5], "sclk before:", tt.uo_out[6])
#     tt.uio_in[1] = 1
#     import time
#     time.sleep_ms(5)
#     print("sclk during hold:", tt.uo_out[6])   # should start toggling if the FSM engaged
#     tt.uio_in[1] = 0
#     time.sleep_ms(5)
#     print("tx_done after:", tt.uo_out[5])
