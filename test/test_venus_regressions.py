"""Hardware-independent regression tests using the standalone tool's HA stubs."""

import unittest

import test_tool


class ScalingTests(unittest.TestCase):
    def test_hardware_and_firmware_boundaries(self):
        matrix = test_tool.coordinator_module.CompatibilityMatrix
        for firmware, temp, capacity in (
            (138, 250, 100),
            (139, 25, 1000),
            (142, 25, 1000),
            (143, 250, 100),
            (144, 250, 100),
            (156, 250, 100),
        ):
            with self.subTest(firmware=firmware):
                compat = matrix("VenusE 3.0", firmware)
                self.assertEqual(compat.scale_value(250, "bat_temp"), temp)
                self.assertEqual(compat.scale_value(100, "bat_capacity"), capacity)
        for firmware, temp, capacity in ((153, 250, 1), (154, 2500, 100)):
            with self.subTest(hardware=2, firmware=firmware):
                compat = matrix("VenusE", firmware)
                self.assertEqual(compat.scale_value(250, "bat_temp"), temp)
                self.assertEqual(compat.scale_value(100, "bat_capacity"), capacity)


if __name__ == "__main__":
    unittest.main()
