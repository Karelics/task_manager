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

# Thirdparty
from task_manager_test_utils import TaskManagerTestNode

# Task Manager messages
from task_manager_msgs.msg import TaskStatus


class TestPauseRaces(TaskManagerTestNode):
    """Pause, resume, cancel and start requests that overlap in time.

    The slow mock servers keep one operation in flight long enough for the second request to arrive during it, so the
    interleavings are deterministic. The tests are expected to fail until the control lock and the client state machine
    exist.
    """

    # Time to let a pause or resume request reach the client before the next request is sent
    REQUEST_SETTLE_TIME = 0.3

    def _start_and_wait(self, task_name: str, task_id: str):
        goal_handle = self.start_fibonacci_action_task(task_name=task_name, run_time_secs=30, task_id=task_id)
        self.wait_for_task_status(task_id, TaskStatus.IN_PROGRESS)
        return goal_handle

    def _success(self, goal_handle) -> bool:
        return json.loads(self.get_result_within(goal_handle).task_result)["success"]

    def _clean_up(self, task_ids: list[str]) -> None:
        self.execute_cancel_task(task_ids)

    @unittest.expectedFailure
    def test_b2_resume_during_pause_is_not_lost(self):
        """A resume that arrives while a pause is in flight waits for the pause and then resumes the task.

        Currently the resume is a silent no-op because the task is not PAUSED yet, and the task ends PAUSED although the
        resume reported success.
        """
        self._start_and_wait("fibonacci_slow_cancel", "1")
        try:
            pause = self.start_pause_task(["1"])
            time.sleep(self.REQUEST_SETTLE_TIME)
            resume = self.start_resume_task(["1"])

            self.assertTrue(self._success(pause))
            self.assertTrue(self._success(resume))

            self.wait_for_task_status("1", TaskStatus.IN_PROGRESS, timeout=2.0)
        finally:
            self._clean_up(["1"])

    @unittest.expectedFailure
    def test_b2_cancel_during_pause_wins(self):
        """A cancel that arrives while a pause is in flight cancels the task.

        Currently the cancel is taken as the end of the pause: the task ends PAUSED and the cancel fails after its
        timeout.
        """
        task = self._start_and_wait("fibonacci_slow_cancel", "1")
        try:
            pause = self.start_pause_task(["1"])
            time.sleep(self.REQUEST_SETTLE_TIME)
            cancel = self.start_cancel_task(["1"])

            self.assertTrue(self._success(cancel))
            self.assertEqual(self.get_result_within(task, timeout=2.0).task_status, TaskStatus.CANCELED)
            # What the pause request returns is not agreed yet (see the transition table), so only check that it ends
            # with a final status. The task itself was checked above to end CANCELED, not left PAUSED.
            self.assertIn(self.get_result_within(pause).task_status, (TaskStatus.DONE, TaskStatus.ERROR))
        finally:
            self._clean_up(["1"])

    @unittest.expectedFailure
    def test_b2_resume_of_blocking_task_and_start_of_another_do_not_run_together(self):
        """A blocking task that is being resumed and a blocking task that is being started leave one running.

        The resumed task counts as paused until its goal is accepted (1 s with this server), so for that long the new
        blocking task finds nothing to conflict with. Currently both end up IN_PROGRESS.
        """
        self._start_and_wait("fibonacci_slow_accept_blocking", "resumed")
        try:
            self.execute_pause_task(["resumed"])
            self.wait_for_task_status("resumed", TaskStatus.PAUSED)
            resume = self.start_resume_task(["resumed"])
            time.sleep(self.REQUEST_SETTLE_TIME)  # Inside the 1 s accept window of the resumed goal

            self.start_fibonacci_action_task(task_name="fibonacci_blocking", run_time_secs=30, task_id="started")
            # Which of the two requests loses, and what the losing request returns, is not agreed yet (see the
            # transition table), so the resume result is only waited for.
            self.get_result_within(resume)
            time.sleep(self.REQUEST_SETTLE_TIME)  # Let the active tasks topic catch up

            running = [
                task_id
                for task_id in ("resumed", "started")
                if self.get_active_tasks()[task_id].task_status == TaskStatus.IN_PROGRESS
            ]
            self.assertLessEqual(len(running), 1, f"Blocking tasks running together: {running}")
        finally:
            self._clean_up(["resumed", "started"])

    @unittest.expectedFailure
    def test_b14_cancel_during_resume_cancels_the_task(self):
        """A cancel that arrives before the resumed goal has been accepted cancels the new goal once it has one.

        Currently there is no goal handle in that window, so the cancel fails and the resumed task keeps running.
        """
        task = self._start_and_wait("fibonacci_slow_accept", "1")
        try:
            self.execute_pause_task(["1"])
            self.wait_for_task_status("1", TaskStatus.PAUSED)
            resume = self.start_resume_task(["1"])
            time.sleep(self.REQUEST_SETTLE_TIME)  # Inside the 1 s accept window of the resumed goal

            cancel_response = self.execute_cancel_task(["1"])

            self.assertTrue(json.loads(cancel_response.result.task_result)["success"])
            self.assertEqual(self.get_result_within(task, timeout=3.0).task_status, TaskStatus.CANCELED)
            # What the overtaken resume request returns is not agreed yet (see the transition table), so only check
            # that it ends with a final status.
            self.assertIn(self.get_result_within(resume).task_status, (TaskStatus.DONE, TaskStatus.ERROR))
        finally:
            self._clean_up(["1"])


if __name__ == "__main__":
    unittest.main()
