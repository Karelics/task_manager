#  ------------------------------------------------------------------
#   Copyright 2024 Karelics Oy
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.
#  ------------------------------------------------------------------

import dataclasses
import threading
import unittest
from time import sleep
from unittest.mock import Mock

# ROS
import rclpy
from rclpy.action import CancelResponse, GoalResponse
from rclpy.executors import MultiThreadedExecutor
from rclpy.task import Future

# Thirdparty
from mock_servers import create_fib_action_server

# ROS messages
from example_interfaces.action import Fibonacci

# Task Manager messages
from task_manager_msgs.msg import TaskStatus

# Task Manager
from task_manager.task_client import ActionTaskClient, CancelTaskFailedError, PauseTaskFailedError, TaskStartError
from task_manager.task_details import TaskDetails
from task_manager.task_specs import TaskServerType, TaskSpecs

# pylint: disable=duplicate-code, protected-access
# The init is very similar to test_service_task_client, but it is fine in this case


class TestActionTaskClient(unittest.TestCase):
    """Integration tests for ActionTaskClient."""

    def setUp(self) -> None:
        rclpy.init()

        self._node = rclpy.create_node("test_node")
        self.fibonacci_server = create_fib_action_server(self._node, "fibonacci")
        self.executor = MultiThreadedExecutor()

        self.executor.add_node(self._node)
        self.spin_thread = threading.Thread(target=self.executor.spin, daemon=True)
        self.spin_thread.start()

        self._task_specs = TaskSpecs(
            task_name="fibonacci",
            blocking=True,
            cancel_on_stop=True,
            topic="/fibonacci",
            cancel_reported_as_success=False,
            msg_interface=Fibonacci,
            reentrant=True,
            task_server_type=TaskServerType.ACTION,
        )

        self._task_details = TaskDetails(
            task_id="",
            source="",
            status=TaskStatus.RECEIVED,
        )

    def tearDown(self) -> None:
        self._node.destroy_node()
        rclpy.try_shutdown()
        self.spin_thread.join()

    def test_start_task_async_happy_flow(self):
        """Happy flow of starting the task."""
        client = ActionTaskClient(self._node, self._task_details, self._task_specs, action_clients={})
        client.start_task_async(Fibonacci.Goal(order=1))

        self.assertEqual(client.task_details.status, TaskStatus.IN_PROGRESS)
        client._goal_done.wait(timeout=5)
        self.assertEqual(client.task_details.status, TaskStatus.DONE)
        self.assertEqual(client.task_details.result, Fibonacci.Result(sequence=[0, 1]))

    def test_start_task_async_server_not_available(self):
        """Action server is not available when starting a task."""
        self._task_specs.topic = "non_existing"
        client = ActionTaskClient(self._node, self._task_details, self._task_specs, action_clients={})
        client.server_wait_timeout = 0.2
        with self.assertRaises(TaskStartError):
            client.start_task_async(Fibonacci.Goal(order=1))
        self.assertEqual(client.task_details.status, TaskStatus.ERROR)

    def test_start_task_async_server_wait_timeout(self):
        """Action server doesn't accept the goal within a given time limit when starting a task."""

        def sleep_goal_callback(_):
            """Makes the Action Server's goal_callback to hang, eventually timing out the task start."""
            sleep(1.0)
            return GoalResponse.ACCEPT

        client = ActionTaskClient(self._node, self._task_details, self._task_specs, action_clients={})
        client.server_wait_timeout = 0.2
        self.fibonacci_server.register_goal_callback(sleep_goal_callback)
        with self.assertRaises(TaskStartError):
            client.start_task_async(Fibonacci.Goal(order=1))
        self.assertEqual(client.task_details.status, TaskStatus.ERROR)
        client._goal_done.wait(5)

    def test_start_task_async_server_not_accepting_goal(self):
        """Action server rejects the goal when trying to start the task."""

        def reject_goal_callback(_):
            """Instantly rejects the goal."""
            return GoalResponse.REJECT

        client = ActionTaskClient(self._node, self._task_details, self._task_specs, action_clients={})
        client.server_wait_timeout = 0.2
        self.fibonacci_server.register_goal_callback(reject_goal_callback)
        with self.assertRaises(TaskStartError):
            client.start_task_async(Fibonacci.Goal(order=1))
        self.assertEqual(client.task_details.status, TaskStatus.ERROR)

    def test_cancel_task_happy_flow(self):
        """Task cancel passes successfully."""
        client = ActionTaskClient(self._node, self._task_details, self._task_specs, action_clients={})
        client.start_task_async(Fibonacci.Goal(order=1))
        client.cancel_task()
        self.assertEqual(client.task_details.status, TaskStatus.CANCELED)

    def test_cancel_task_rejected(self):
        """Action server rejects the cancel request, while trying to cancel a task."""

        def reject_cancel_callback(_):
            return CancelResponse.REJECT

        client = ActionTaskClient(self._node, self._task_details, self._task_specs, action_clients={})
        self.fibonacci_server.register_cancel_callback(reject_cancel_callback)
        client.start_task_async(Fibonacci.Goal(order=5))
        with self.assertRaises(CancelTaskFailedError):
            client.cancel_task()
        self.assertEqual(client.task_details.status, TaskStatus.IN_PROGRESS)

        # Finally, cancel the goal to avoid unnecessary error prints in the end of the test
        def accept_cancel_callback(_):
            return CancelResponse.ACCEPT

        self.fibonacci_server.register_cancel_callback(accept_cancel_callback)
        client.cancel_task()

    def test_cancel_accept_task_takes_too_long(self):
        """Action doesn't accept the cancellation within a given time limit."""

        def sleep_cancel_callback(_):
            sleep(0.5)
            return CancelResponse.ACCEPT

        self._task_specs.cancel_timeout = 0.2
        client = ActionTaskClient(self._node, self._task_details, self._task_specs, action_clients={})

        self.fibonacci_server.register_cancel_callback(sleep_cancel_callback)
        client.start_task_async(Fibonacci.Goal(order=5))
        with self.assertRaises(CancelTaskFailedError):
            client.cancel_task()
        self.assertEqual(client.task_details.status, TaskStatus.IN_PROGRESS)

        # Finally, wait for the goal to finish to avoid error logs
        client._goal_done.wait(timeout=5)

    def test_cancel_task_takes_too_long(self):
        """Action takes too long to actually cancel the task."""

        def execute_cb(_goal_handle):
            """Sleeps for 1 second and doesn't react to cancel commands."""
            sleep(1)
            return Fibonacci.Result()

        self._task_specs.cancel_timeout = 0.2
        client = ActionTaskClient(self._node, self._task_details, self._task_specs, action_clients={})
        self.fibonacci_server.register_execute_callback(execute_cb)
        client.start_task_async(Fibonacci.Goal(order=0))
        with self.assertRaises(CancelTaskFailedError):
            client.cancel_task()

        self.assertEqual(client.task_details.status, TaskStatus.IN_PROGRESS)
        # Finally, wait for the goal to finish to avoid error logs
        client._goal_done.wait(timeout=5)

    def test_cancel_task_goal_not_known_by_server(self) -> None:
        """Action server doesn't know the goal when trying to cancel it."""
        client = ActionTaskClient(self._node, self._task_details, self._task_specs, action_clients={})
        client.start_task_async(Fibonacci.Goal(order=1))
        self.fibonacci_server.destroy()
        self.fibonacci_server = create_fib_action_server(self._node, "fibonacci")
        client.cancel_task()
        self.assertEqual(client.task_details.status, TaskStatus.CANCELED)

    def test_cancel_task_goal_terminated_before_cancel(self) -> None:
        """Checks that calling cancel after a task finished does not change the task's end status."""
        client = ActionTaskClient(self._node, self._task_details, self._task_specs, action_clients={})
        client.start_task_async(Fibonacci.Goal(order=0))
        client._goal_done.wait(timeout=1)
        client.cancel_task()
        self.assertEqual(client.task_details.status, TaskStatus.DONE)

    def test_cancel_task_goal_terminated_before_cancel_waiting_for_result(self) -> None:
        """Case where the goal is canceled when it already finished but the goal_done_cb did not finish yet."""
        client = ActionTaskClient(self._node, self._task_details, self._task_specs, action_clients={})
        original_done_cb = client._goal_done_cb

        def done_cb(future: Future) -> None:
            sleep(1.0)  # Simulate a delay in receiving the result
            original_done_cb(future)

        client._goal_done_cb = done_cb

        client.start_task_async(Fibonacci.Goal(order=0))
        sleep(0.3)  # Have the goal finish (at least on the server side) before canceling
        client.cancel_task()
        client._goal_done.wait(timeout=1)
        self.assertEqual(client.task_details.status, TaskStatus.DONE)

    def test_pause_resume_happy_flow(self):
        """Pausing stops the goal and sets status to PAUSED; resuming restarts it and it can finish normally."""
        client = ActionTaskClient(self._node, self._task_details, self._task_specs, action_clients={})
        client.start_task_async(Fibonacci.Goal(order=5))
        sleep(0.2)  # Let the goal get into execution before pausing it

        client.pause_task()
        self.assertEqual(client.task_details.status, TaskStatus.PAUSED)
        self.assertFalse(client.goal_done)

        client.resume_task()
        self.assertEqual(client.task_details.status, TaskStatus.IN_PROGRESS)

        client._goal_done.wait(timeout=10)
        self.assertEqual(client.task_details.status, TaskStatus.DONE)

    def _pause_client_of_server_that_finishes_on_cancel(self, on_cancel: str) -> tuple[ActionTaskClient, Mock]:
        """Pauses a running task whose server finishes the goal ("succeed" or "abort") when it is cancelled.

        The goal is long enough that it cannot finish on its own before the pause-cancel arrives.
        :return: The task client, and a mock registered as its done-callback.
        """
        action_name = f"fibonacci_{on_cancel}_on_cancel"
        create_fib_action_server(self._node, action_name, on_cancel=on_cancel)
        task_specs = dataclasses.replace(self._task_specs, task_name=action_name, topic=f"/{action_name}")
        client = ActionTaskClient(self._node, self._task_details, task_specs, action_clients={})
        done_callback = Mock()
        client.register_done_callback(done_callback)

        client.start_task_async(Fibonacci.Goal(order=30))
        sleep(0.2)  # Let the goal get into execution before pausing it
        client.pause_task()
        return client, done_callback

    @unittest.expectedFailure
    def test_b1_pause_succeed_on_cancel_server_is_paused(self):
        """A server that succeeds when cancelled is still paused: the task is PAUSED and not reported as finished."""
        client, done_callback = self._pause_client_of_server_that_finishes_on_cancel("succeed")

        self.assertEqual(client.task_details.status, TaskStatus.PAUSED)
        self.assertFalse(client.goal_done)
        done_callback.assert_not_called()

    @unittest.expectedFailure
    def test_b1_pause_abort_on_cancel_server_is_paused(self):
        """A server that aborts when cancelled is still paused: the task is PAUSED and not reported as finished."""
        client, done_callback = self._pause_client_of_server_that_finishes_on_cancel("abort")

        self.assertEqual(client.task_details.status, TaskStatus.PAUSED)
        self.assertFalse(client.goal_done)
        done_callback.assert_not_called()

    def test_resume_without_pause_is_noop(self):
        """Resuming a task that was never paused does not affect it."""
        client = ActionTaskClient(self._node, self._task_details, self._task_specs, action_clients={})
        client.start_task_async(Fibonacci.Goal(order=0))

        client.resume_task()

        client._goal_done.wait(timeout=5)
        self.assertEqual(client.task_details.status, TaskStatus.DONE)

    def test_pause_already_finished_task_fails(self):
        """Pausing a task that has already finished raises."""
        client = ActionTaskClient(self._node, self._task_details, self._task_specs, action_clients={})
        client.start_task_async(Fibonacci.Goal(order=0))
        client._goal_done.wait(timeout=5)

        with self.assertRaises(PauseTaskFailedError):
            client.pause_task()


if __name__ == "__main__":
    unittest.main()
