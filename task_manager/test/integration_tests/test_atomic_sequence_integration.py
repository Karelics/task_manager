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
import json
import time
import unittest

# ROS
from rclpy.action.server import ActionServer, CancelResponse, ServerGoalHandle
from rclpy.callback_groups import ReentrantCallbackGroup

# Thirdparty
from rosbridge_library.internal.message_conversion import extract_values
from task_manager_test_utils import TaskManagerTestNode

# ROS messages
from action_msgs.msg import GoalStatus
from example_interfaces.action import Fibonacci

# Task Manager messages
from task_manager_msgs.action import AtomicSequence, ExecuteTask, Mission, PerformInParallel
from task_manager_msgs.msg import SubtaskGoal, TaskStatus

# Task Manager
from task_manager.task_client import TaskClient
from task_manager.task_specs import TaskServerType, TaskSpecs

# pylint: disable=protected-access


class RecordingActionServer:  # pylint: disable=too-few-public-methods
    """Fibonacci action server that records how many goals it received.

    A goal runs for `order` * 0.1 seconds. On cancel it either cancels normally or, with abort_on_cancel, aborts - to
    simulate servers that don't report cancellation properly.
    """

    def __init__(self, node, action_name: str, abort_on_cancel: bool = False):
        self.goals_received = 0
        self._abort_on_cancel = abort_on_cancel
        self._server = ActionServer(
            node=node,
            action_type=Fibonacci,
            action_name=action_name,
            execute_callback=self._execute_cb,
            cancel_callback=lambda _goal_handle: CancelResponse.ACCEPT,
            callback_group=ReentrantCallbackGroup(),
        )

    def _execute_cb(self, goal_handle: ServerGoalHandle) -> Fibonacci.Result:
        self.goals_received += 1
        end = time.time() + goal_handle.request.order * 0.1
        while time.time() < end:
            if goal_handle.is_cancel_requested:
                if self._abort_on_cancel:
                    goal_handle.abort()
                else:
                    goal_handle.canceled()
                return Fibonacci.Result()
            time.sleep(0.01)
        goal_handle.succeed()
        return Fibonacci.Result()

    def destroy(self):
        """Destroys the underlying action server."""
        self._server.destroy()


def subtask(task_id: str, task_name: str, run_time_tenths: int = 1) -> SubtaskGoal:
    """SubtaskGoal for one of the recording test tasks."""
    return SubtaskGoal(task_id=task_id, task_name=task_name, task_data=json.dumps({"order": run_time_tenths}))


def service_subtask(task_id: str, run_time_secs: int) -> SubtaskGoal:
    """SubtaskGoal for the AddTwoInts service test task, which runs for a + b seconds."""
    return SubtaskGoal(
        task_id=task_id, task_name="add_two_ints_non_blocking", task_data=json.dumps({"a": run_time_secs, "b": 0})
    )


def atomic_sequence_subtask(task_id: str, subtasks: list[SubtaskGoal]) -> SubtaskGoal:
    """SubtaskGoal running the given subtasks in a system/atomic_sequence."""
    goal = AtomicSequence.Goal(subtasks=subtasks)
    return SubtaskGoal(task_id=task_id, task_name="system/atomic_sequence", task_data=json.dumps(extract_values(goal)))


class AtomicSequenceTests(TaskManagerTestNode):
    """Integration tests for system/atomic_sequence: a group of subtasks that is paused as a unit and restarts from its
    first subtask on resume."""

    def setUp(self) -> None:
        super().setUp()
        self.nav_server = RecordingActionServer(self.test_tasks_node, "atomic_sequence_test/nav")
        self.work_server = RecordingActionServer(self.test_tasks_node, "atomic_sequence_test/work")
        self.abort_server = RecordingActionServer(
            self.test_tasks_node, "atomic_sequence_test/work_abort_on_cancel", abort_on_cancel=True
        )
        self._declare_test_task("nav", "/atomic_sequence_test/nav")
        self._declare_test_task("work", "/atomic_sequence_test/work")
        self._declare_test_task("work_b", "/atomic_sequence_test/work")
        self._declare_test_task("work_abort_on_cancel", "/atomic_sequence_test/work_abort_on_cancel")

    def tearDown(self) -> None:
        for server in (self.nav_server, self.work_server, self.abort_server):
            server.destroy()
        super().tearDown()

    def _declare_test_task(self, task_name: str, topic: str) -> None:
        self.task_manager_node.known_tasks[task_name] = TaskSpecs(
            task_name=task_name,
            topic=topic,
            msg_interface=Fibonacci,
            task_server_type=TaskServerType.ACTION,
            cancel_timeout=2.0,
        )

    def _start_mission(self, subtasks: list[SubtaskGoal]):
        goal = ExecuteTask.Goal(
            task_name="system/mission",
            task_data=json.dumps(extract_values(Mission.Goal(subtasks=subtasks))),
            source="TEST",
        )
        return self._start_task(goal)

    def _active_clients(self) -> dict[str, TaskClient]:
        return {
            client.task_details.task_id: client for client in self.task_manager_node.active_tasks.get_active_tasks()
        }

    def _two_pair_mission(self, work_task: str = "work") -> list[SubtaskGoal]:
        return [
            atomic_sequence_subtask("c1", [subtask("nav1", "nav"), subtask("work1", work_task, run_time_tenths=20)]),
            atomic_sequence_subtask("c2", [subtask("nav2", "nav"), subtask("work2", "work")]),
        ]

    def test_mission_of_atomic_sequences_succeeds(self):
        """All the atomic sequence subtasks run once, in order, and the mission succeeds."""
        mission_handle = self._start_mission(
            [
                atomic_sequence_subtask("c1", [subtask("nav1", "nav"), subtask("work1", "work")]),
                atomic_sequence_subtask("c2", [subtask("nav2", "nav"), subtask("work2", "work")]),
            ]
        )

        response = mission_handle.get_result()

        self.assertEqual(response.status, GoalStatus.STATUS_SUCCEEDED)
        self.assertEqual(self.nav_server.goals_received, 2)
        self.assertEqual(self.work_server.goals_received, 2)

    def _assert_pause_resume_reruns_first_step(self, pause_target: str, resume_target: str, work_task: str = "work"):
        """Pauses the first atomic sequence while its second subtask (work1) runs, then resumes: the atomic sequence
        must rerun its navigation subtask first, and the whole mission must still succeed."""
        work_server = self.abort_server if work_task == "work_abort_on_cancel" else self.work_server
        mission_handle = self._start_mission(self._two_pair_mission(work_task))
        self.wait_for_task_status("work1", TaskStatus.IN_PROGRESS)
        mission_id = self.get_task_id("system/mission")
        targets = {"mission": mission_id, "atomic_sequence": "c1", "child": "work1", "finished_child": "nav1"}

        pause_response = self.execute_pause_task([targets[pause_target]])

        self.assertEqual(json.loads(pause_response.result.task_result)["success"], True)
        self.wait_for_task_status("c1", TaskStatus.PAUSED)
        self.wait_for_task_status(mission_id, TaskStatus.PAUSED)
        self.assertNotIn("work1", self._active_clients())  # Cancelled with the atomic sequence, not paused on its own
        self.assertEqual(self.nav_server.goals_received, 1)

        resume_response = self.execute_resume_task([targets[resume_target]])

        self.assertEqual(json.loads(resume_response.result.task_result)["success"], True)
        self.wait_until(lambda: self.nav_server.goals_received == 2)  # Navigation reran before work1
        self.wait_until(lambda: work_server.goals_received == 2)
        response = mission_handle.get_result()
        self.assertEqual(response.status, GoalStatus.STATUS_SUCCEEDED)
        self.assertEqual(self.nav_server.goals_received, 3)

    def test_pause_and_resume_by_mission_id(self):
        """Pausing and resuming the outer mission restarts the running atomic sequence from its first subtask."""
        self._assert_pause_resume_reruns_first_step("mission", "mission")

    def test_pause_and_resume_by_atomic_sequence_id(self):
        """Pausing and resuming the atomic sequence itself restarts it from its first subtask."""
        self._assert_pause_resume_reruns_first_step("atomic_sequence", "atomic_sequence")

    def test_pause_by_child_id(self):
        """Pausing the atomic sequence's running child pauses the whole atomic sequence instead of just the child."""
        self._assert_pause_resume_reruns_first_step("child", "atomic_sequence")

    def test_pause_and_resume_by_child_id(self):
        """Resuming by the id of the child that was running when it was paused resumes its atomic sequence, even though
        the child itself was cancelled with it."""
        self._assert_pause_resume_reruns_first_step("child", "child")

    def test_pause_by_mission_resume_by_child_id(self):
        """Resuming by the id of a child that was running inside the atomic sequence works whichever id was paused."""
        self._assert_pause_resume_reruns_first_step("mission", "child")

    def test_resume_by_finished_child_id(self):
        """Resuming by the id of a subtask that had already finished before the pause resumes its atomic sequence."""
        self._assert_pause_resume_reruns_first_step("mission", "finished_child")

    def test_pause_by_mission_resume_by_atomic_sequence(self):
        """Resuming via the atomic sequence also clears the paused flag the mission got when it was paused by its own
        id, so the mission continues past the atomic sequence instead of staying paused."""
        self._assert_pause_resume_reruns_first_step("mission", "atomic_sequence")

    def test_pause_with_child_aborting_on_cancel(self):
        """A child whose server aborts instead of cancelling must not turn the pause into a mission failure."""
        self._assert_pause_resume_reruns_first_step("mission", "mission", work_task="work_abort_on_cancel")

    def test_pause_child_nested_deeper_inside_atomic_sequence(self):
        """Pausing a task inside a parallel task inside an atomic sequence pauses the whole atomic sequence."""
        parallel_goal = PerformInParallel.Goal(
            subtasks=[subtask("work1", "work", run_time_tenths=50), subtask("work2", "work_b", run_time_tenths=50)]
        )
        parallel = SubtaskGoal(
            task_id="parallel",
            task_name="system/perform_in_parallel",
            task_data=json.dumps(extract_values(parallel_goal)),
        )
        mission_handle = self._start_mission([atomic_sequence_subtask("c1", [subtask("nav1", "nav"), parallel])])
        self.wait_for_task_status("work1", TaskStatus.IN_PROGRESS)
        self.wait_for_task_status("work2", TaskStatus.IN_PROGRESS)
        mission_id = self.get_task_id("system/mission")

        self.execute_pause_task(["work1"])

        self.wait_for_task_status("c1", TaskStatus.PAUSED)
        self.assertNotIn("parallel", self._active_clients())

        self.execute_resume_task([mission_id])

        self.wait_until(lambda: self.nav_server.goals_received == 2)
        self.execute_cancel_task([mission_id])
        self.assertEqual(mission_handle.get_result().result.task_status, TaskStatus.CANCELED)

    def test_cancel_paused_mission_with_atomic_sequence(self):
        """Cancelling a mission while its atomic sequence is paused cancels both."""
        mission_handle = self._start_mission(self._two_pair_mission())
        self.wait_for_task_status("work1", TaskStatus.IN_PROGRESS)
        mission_id = self.get_task_id("system/mission")
        self.execute_pause_task([mission_id])
        self.wait_for_task_status("c1", TaskStatus.PAUSED)

        self.execute_cancel_task([mission_id])

        self.assertEqual(mission_handle.get_result().result.task_status, TaskStatus.CANCELED)
        self.wait_until(lambda: "c1" not in self._active_clients())
        self.assertEqual(self.nav_server.goals_received, 1)

    def test_nested_atomic_sequence_pauses_outermost(self):
        """Pausing a task inside an atomic sequence nested in another one pauses the outer atomic sequence, and resuming
        reruns it from its first subtask, including the inner atomic sequence."""
        inner = atomic_sequence_subtask("inner", [subtask("nav2", "nav"), subtask("work1", "work", run_time_tenths=20)])
        mission_handle = self._start_mission([atomic_sequence_subtask("outer", [subtask("nav1", "nav"), inner])])
        self.wait_for_task_status("work1", TaskStatus.IN_PROGRESS)
        mission_id = self.get_task_id("system/mission")

        pause_response = self.execute_pause_task(["work1"])

        self.assertEqual(json.loads(pause_response.result.task_result)["success"], True)
        self.wait_for_task_status("outer", TaskStatus.PAUSED)
        self.wait_for_task_status(mission_id, TaskStatus.PAUSED)
        self.assertNotIn("inner", self._active_clients())
        self.assertNotIn("work1", self._active_clients())
        self.assertEqual(self.nav_server.goals_received, 2)

        self.execute_resume_task(["outer"])

        response = mission_handle.get_result()
        self.assertEqual(response.status, GoalStatus.STATUS_SUCCEEDED)
        self.assertEqual(self.nav_server.goals_received, 4)
        self.assertEqual(self.work_server.goals_received, 2)

    def test_resume_nested_atomic_sequence_by_inner_id(self):
        """The inner atomic sequence is cancelled when the outer one is paused, but resuming by its id still resumes the
        outer one."""
        inner = atomic_sequence_subtask("inner", [subtask("nav2", "nav"), subtask("work1", "work", run_time_tenths=20)])
        mission_handle = self._start_mission([atomic_sequence_subtask("outer", [subtask("nav1", "nav"), inner])])
        self.wait_for_task_status("work1", TaskStatus.IN_PROGRESS)
        self.execute_pause_task(["work1"])
        self.wait_for_task_status("outer", TaskStatus.PAUSED)

        resume_response = self.execute_resume_task(["inner"])

        resume_result = json.loads(resume_response.result.task_result)
        self.assertEqual(resume_result["success"], True)
        self.assertEqual(resume_result["successful_resumes"], ["inner"])
        self.assertEqual(mission_handle.get_result().status, GoalStatus.STATUS_SUCCEEDED)
        self.assertEqual(self.nav_server.goals_received, 4)

    def test_resume_by_child_id_fails_after_cancel(self):
        """Once the paused atomic sequence has been cancelled, its children can no longer be resumed."""
        mission_handle = self._start_mission(self._two_pair_mission())
        self.wait_for_task_status("work1", TaskStatus.IN_PROGRESS)
        mission_id = self.get_task_id("system/mission")
        self.execute_pause_task(["work1"])
        self.wait_for_task_status("c1", TaskStatus.PAUSED)
        self.execute_cancel_task([mission_id])
        self.assertEqual(mission_handle.get_result().result.task_status, TaskStatus.CANCELED)

        resume_response = self.execute_resume_task(["work1"])

        self.assertEqual(json.loads(resume_response.result.task_result)["success"], False)

    def test_pause_waits_for_service_subtask_and_reruns_it(self):
        """A service-backed subtask can't be cancelled: pausing waits for it to finish within its cancel_timeout, and
        the atomic sequence then reruns it on resume."""
        mission_handle = self._start_mission(
            [atomic_sequence_subtask("c1", [service_subtask("svc1", run_time_secs=1), subtask("nav1", "nav")])]
        )
        self.wait_for_task_status("svc1", TaskStatus.IN_PROGRESS)

        pause_response = self.execute_pause_task(["c1"])

        self.assertEqual(json.loads(pause_response.result.task_result)["success"], True)
        self.wait_for_task_status("c1", TaskStatus.PAUSED)
        self.assertNotIn("svc1", self._active_clients())
        self.assertEqual(self.nav_server.goals_received, 0)

        self.execute_resume_task(["c1"])

        self.wait_until(lambda: "svc1" in self._active_clients())  # The service subtask runs again
        response = mission_handle.get_result()
        self.assertEqual(response.status, GoalStatus.STATUS_SUCCEEDED)
        self.assertEqual(self.nav_server.goals_received, 1)

    def test_pause_fails_if_service_subtask_outlives_cancel_timeout(self):
        """A service-backed subtask still running after its cancel_timeout makes the pause fail and the atomic sequence
        abort, instead of reporting PAUSED while the service keeps running."""
        mission_handle = self._start_mission(
            [atomic_sequence_subtask("c1", [service_subtask("svc1", run_time_secs=3), subtask("nav1", "nav")])]
        )
        self.wait_for_task_status("svc1", TaskStatus.IN_PROGRESS)

        pause_response = self.execute_pause_task(["c1"])

        self.assertEqual(json.loads(pause_response.result.task_result)["success"], False)
        response = mission_handle.get_result()
        self.assertEqual(response.status, GoalStatus.STATUS_ABORTED)
        self.assertEqual(self.nav_server.goals_received, 0)
        self.wait_until(lambda: "svc1" not in self._active_clients())  # Let the service call finish before teardown

    def test_pause_with_child_that_cannot_cancel_in_time_ends_error(self):
        """Pausing an atomic sequence whose child cancels slower than its cancel_timeout reports the failed pause and
        ends the sequence ERROR (D9), instead of leaving it looking paused or cancelled."""
        self.task_manager_node.known_tasks["fibonacci_slow_cancel"].cancel_timeout = 1.0
        mission_handle = self._start_mission(
            [atomic_sequence_subtask("c1", [subtask("slow1", "fibonacci_slow_cancel", run_time_tenths=50)])]
        )
        self.wait_for_task_status("slow1", TaskStatus.IN_PROGRESS)
        mission_id = self.get_task_id("system/mission")

        pause_response = self.execute_pause_task(["c1"])

        self.assertEqual(json.loads(pause_response.result.task_result)["success"], False)
        self.wait_for_task_status("c1", TaskStatus.ERROR)
        self.assertEqual(self._task_statuses.get("c1"), TaskStatus.ERROR)
        self.assertNotEqual(self._task_statuses.get(mission_id), TaskStatus.PAUSED)
        self.assertEqual(mission_handle.get_result().status, GoalStatus.STATUS_ABORTED)
        self.wait_until(lambda: "slow1" not in self._active_clients(), timeout=8.0)

    def test_stop_while_paused(self):
        """System/stop while an atomic sequence is paused cancels it and its mission, leaving nothing active."""
        mission_handle = self._start_mission(self._two_pair_mission())
        self.wait_for_task_status("work1", TaskStatus.IN_PROGRESS)
        self.execute_pause_task([self.get_task_id("system/mission")])
        self.wait_for_task_status("c1", TaskStatus.PAUSED)

        self.execute_stop_task()

        self.assertEqual(mission_handle.get_result().result.task_status, TaskStatus.CANCELED)
        self.wait_until(lambda: not self._active_clients())
        self.assertEqual(self.nav_server.goals_received, 1)


if __name__ == "__main__":
    unittest.main()
