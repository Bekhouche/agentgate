import asyncio
import unittest

from agentgate.scheduler import PriorityGate


class PriorityGateTest(unittest.TestCase):
    def test_capacity_and_priority_order(self):
        async def go():
            gate, order, running, peak = PriorityGate(2), [], [0], [0]

            async def job(name, prio, delay):
                await asyncio.sleep(delay)  # arrive in a known order
                async with gate.slot(prio):
                    running[0] += 1
                    peak[0] = max(peak[0], running[0])
                    order.append(name)
                    await asyncio.sleep(0.05)
                    running[0] -= 1

            # two batch jobs take both slots; then batch b3 and interactive i1 wait; i1 must go first
            await asyncio.gather(job("b1", 1, 0), job("b2", 1, 0),
                                 job("b3", 1, 0.01), job("i1", 0, 0.02))
            return order, peak[0], gate.busy
        order, peak, busy = asyncio.run(go())
        self.assertEqual(order[:2], ["b1", "b2"])
        self.assertEqual(order[2:], ["i1", "b3"])
        self.assertEqual(peak, 2)
        self.assertEqual(busy, 0)

    def test_cancelled_waiter_does_not_leak_a_slot(self):
        async def go():
            gate = PriorityGate(1)

            async def hold():
                async with gate.slot():
                    await asyncio.sleep(0.05)

            async def wait():
                async with gate.slot():
                    pass

            holder = asyncio.create_task(hold())
            await asyncio.sleep(0)
            waiter = asyncio.create_task(wait())
            await asyncio.sleep(0.01)
            waiter.cancel()
            await holder
            async with gate.slot():  # must not deadlock
                pass
            return gate.busy
        self.assertEqual(asyncio.run(go()), 0)


if __name__ == "__main__":
    unittest.main()
