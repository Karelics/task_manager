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
import threading
import time
import unittest
import uuid
from asyncio import Future
from collections.abc import Callable

# ROS
import rclpy
from rclpy import Parameter
from rclpy.action.client import ActionClient, ClientGoalHandle
from rclpy.action.server import CancelResponse
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import QoSDurabilityPolicy, QoSProfile, QoSReliabilityPolicy

# Thirdparty
from mock_servers import create_add_two_ints_service, create_fib_action_server
from rosbridge_library.internal.message_conversion import extract_values

# ROS messages
from example_interfaces.action import Fibonacci
from example_interfaces.srv import AddTwoInts

# Task Manager messages
from task_manager_msgs.action import ExecuteTask, Mission, PerformInParallel, Wait
from task_manager_msgs.msg import ActiveTask, ActiveTaskArray, SubtaskGoal
from task_manager_msgs.srv import CancelTasks, PauseTasks, ResumeTasks, StopTasks

# Task Manager
from task_manager.active_tasks import ActiveTasks
from task_manager.task_manager_node import TaskManager
from task_manager.task_registrator import TaskRegistrator
from task_manager.task_specs import TaskServerType, TaskSpecs

# pylint: disable=too-few-public-methods  # helper class for tests
# pylint: disable=protected-access

TASK_TOPIC_PREFIX = "/test/task"

# Seconds the "slow" mock servers take: to end a goal after accepting a cancel, and to answer a goal request
SLOW_CANCEL_DELAY = 3.0
SLOW_ACCEPT_DELAY = 1.0


class TaskManagerTestNode(unittest.TestCase):  # pylint: disable=too-many-public-methods
    """Sets up a spinning node and test tasks for the tests that require them."""

    # num_threads defaults to CPU core count. In GitHub Action pipelines, there are only 2 CPU cores available,
    # causing ROS messages to hang during the tests due to insufficient amount of maximum threads.
    EXECUTOR_NUM_THREADS = 10

    # Cancel timeout of the parallel executor while it waits for its subtasks to finish after a cancel
    PARALLEL_EXECUTOR_CANCEL_TIMEOUT = 1.5

    def setUp(self) -> None:
        rclpy.init()
        # Before starting task nodes, override the default ROS topic to not interfere with the normal ones
        TaskRegistrator.TASK_TOPIC_PREFIX = TASK_TOPIC_PREFIX

        params = TaskManagerNodeParams(parallel_executor_cancel_timeout=self.PARALLEL_EXECUTOR_CANCEL_TIMEOUT)
        params.add_fibonacci_task(task_name="fibonacci")
        params.add_fibonacci_task(task_name="fibonacci_2")
        params.add_fibonacci_task(task_name="fibonacci_blocking", blocking=True)
        params.add_fibonacci_task(task_name="fibonacci_blocking_2", blocking=True)
        params.add_fibonacci_task(task_name="fibonacci_cancel_on_stop", cancel_on_stop=True)
        params.add_fibonacci_task(task_name="fibonacci_non_cancelable", cancel_on_stop=True)
        params.add_fibonacci_task(task_name="fibonacci_blocking_non_cancelable", blocking=True)
        params.add_fibonacci_task(task_name="fibonacci_succeed_on_cancel")
        params.add_fibonacci_task(task_name="fibonacci_abort_on_cancel")
        params.add_fibonacci_task(task_name="fibonacci_slow_cancel", cancel_on_stop=True)
        params.add_fibonacci_task(task_name="fibonacci_slow_accept")
        params.add_fibonacci_task(task_name="fibonacci_slow_accept_blocking", blocking=True)
        params.add_service_task_add_two_ints(task_name="add_two_ints", blocking=True)
        params.add_service_task_add_two_ints(task_name="add_two_ints_non_blocking", blocking=False)

        self.task_manager_node: TaskManager = TaskManager(
            active_tasks=ActiveTasks(), parameter_overrides=params.get_params()
        )
        self.task_manager_node.declare_tasks()
        self.task_manager_node.setup_system_tasks()

        self.test_tasks_node = TestTasksNode()

        self.executor = MultiThreadedExecutor(num_threads=self.EXECUTOR_NUM_THREADS)

        self.executor.add_node(self.task_manager_node)
        self.executor.add_node(self.test_tasks_node)
        self.spin_thread = threading.Thread(target=self.executor.spin, daemon=True)
        self.spin_thread.start()

        self.execute_task_client = ActionClient(self.task_manager_node, ExecuteTask, "/task_manager/execute_task")
        self.execute_task_client.wait_for_server(1)

        # Track the active tasks to track which tasks have started their execution

        qos_profile = QoSProfile(
            depth=10,
            durability=QoSDurabilityPolicy.TRANSIENT_LOCAL,
            reliability=QoSReliabilityPolicy.RELIABLE,
        )
        self.task_manager_node.create_subscription(
            ActiveTaskArray, "/task_manager/active_tasks", self._active_tasks_cb, qos_profile=qos_profile
        )
        self._tasks_started = []
        self._task_statuses = {}
        self._current_active_tasks = {}

    def _active_tasks_cb(self, active_tasks_msg) -> None:
        for active_task in active_tasks_msg.active_tasks:
            if active_task.task_id not in self._tasks_started:
                self._tasks_started.append(active_task.task_id)
            self._task_statuses[active_task.task_id] = active_task.task_status
            self._current_active_tasks[active_task.task_id] = active_task

    def tearDown(self) -> None:
        # Releases the node entities even if the executor's spin thread died on an exception
        self.executor.shutdown()
        self.task_manager_node.destroy_node()
        self.test_tasks_node.destroy_node()
        rclpy.try_shutdown()
        self.spin_thread.join()

    @staticmethod
    def _get_response(future, timeout=5) -> ClientGoalHandle:
        start = time.time()
        while not future.done():
            assert time.time() - start < timeout
            time.sleep(0.01)
        return future.result()

    @staticmethod
    def wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
        """Polls the condition until it is true, fails with an AssertionError if it is not met within the timeout."""
        start = time.time()
        while not condition():
            assert time.time() - start < timeout, "Condition not met within timeout"
            time.sleep(0.01)

    def wait_for_task_start(self, task_id: str, timeout: float = 5.0) -> None:
        """Utility function to wait for the task to be started."""
        self.wait_until(lambda: task_id in self._tasks_started, timeout)

    def wait_for_task_status(self, task_id: str, status: str, timeout: float = 5.0) -> None:
        """Utility function to wait until the active tasks topic reports the given task with the given status."""
        self.wait_until(lambda: self._task_statuses.get(task_id) == status, timeout)

    def get_active_tasks(self) -> dict[str, ActiveTask]:
        """Returns the current active tasks as a dictionary mapping task IDs to ActiveTask instances."""
        return self._current_active_tasks

    def start_mission(self, mission_goal: Mission.Goal, task_id: str | None = None) -> ClientGoalHandle:
        """Starts system/mission with the given goal and returns the goal handle.

        :param mission_goal: Goal of the mission, with its subtasks.
        :param task_id: Task id of the mission. Autogenerated if empty.
        """
        goal = ExecuteTask.Goal(task_name="system/mission", task_data=json.dumps(extract_values(mission_goal)))
        if task_id is not None:
            goal.task_id = task_id
        return self._start_task(goal)

    def start_parallel_task(self, subtasks: list[SubtaskGoal], task_id: str | None = None) -> ClientGoalHandle:
        """Starts system/perform_in_parallel with the given subtasks and returns the goal handle.

        :param subtasks: Subtasks to run in parallel.
        :param task_id: Task id of the parallel task. Autogenerated if empty.
        """
        goal = ExecuteTask.Goal(
            task_name="system/perform_in_parallel",
            task_data=json.dumps(extract_values(PerformInParallel.Goal(subtasks=subtasks))),
        )
        if task_id is not None:
            goal.task_id = task_id
        return self._start_task(goal)

    def get_task_id(self, task_name: str, exclude: tuple[str, ...] = ()) -> str:
        """Returns the task id of a running task with the given name, read from the active tasks topic.

        Call it after wait_for_task_start() of a task that starts after the wanted one (for example a subtask of it), so
        that the wanted task has certainly been published. For majority of the tests, we assume that there will be only
        one task with the given name running at a time.

        :param task_name: Name of the task, for example "system/perform_in_parallel".
        :param exclude: Task ids to skip, for tests with more than one task of the same name.
        :raises StopIteration: If no matching task has been published.
        """
        return next(
            task_id
            for task_id, task in self.get_active_tasks().items()
            if task.task_name == task_name and task_id not in exclude
        )

    def start_fibonacci_action_task(
        self, task_name: str = "fibonacci", run_time_secs: int = 3, task_id: str | None = None
    ) -> ClientGoalHandle:
        """Creates the goal and starts Fibonacci task.

        :param task_name: name of the task, will be prefixed with TASK_TOPIC_PREFIX to get the action topic
        :param task_id: Unique ID for the task. Autogenerated if empty.
        :param run_time_secs: Run time in seconds. 0 completes the task as fast as possible
        """
        task_goal = create_fibonacci_task_goal(task_name=task_name, run_time_secs=run_time_secs, task_id=task_id)
        return self._start_task(task_goal)

    def start_add_two_ints_service_task(
        self,
        task_id: str | None = None,
        task_name: str = "add_two_ints",
        run_time_secs: int = 0,
        request: AddTwoInts.Request | None = None,
    ) -> ClientGoalHandle:
        """Creates the goal and starts the Add Two Ints Service task."""
        goal = create_add_two_ints_task_goal(task_id, task_name, run_time_secs, request)
        return self._start_task(goal)

    def _start_task(self, goal) -> ClientGoalHandle:
        future: Future = self.execute_task_client.send_goal_async(goal)
        goal_handle = self._get_response(future)
        return goal_handle

    def execute_stop_task(self) -> ExecuteTask.Result:
        """Calls system/stop."""
        task_data = json.dumps(extract_values(StopTasks.Request()))
        goal = ExecuteTask.Goal(task_name="system/stop", task_data=task_data, source="")
        goal_handle = self._start_task(goal=goal)
        return goal_handle.get_result()

    def start_cancel_task(self, task_ids: list[str]) -> ClientGoalHandle:
        """Starts system/cancel_task with given task IDs and returns at once, without waiting for the result."""
        cancel_goal = CancelTasks.Request()
        cancel_goal.cancelled_tasks = task_ids
        task_data = json.dumps(extract_values(cancel_goal))
        return self._start_task(ExecuteTask.Goal(task_name="system/cancel_task", task_data=task_data, source=""))

    def start_pause_task(self, task_ids: list[str], paused_by: str | None = None) -> ClientGoalHandle:
        """Starts system/pause_task with given task IDs and returns at once, without waiting for the result."""
        pause_goal = PauseTasks.Request()
        pause_goal.paused_tasks = task_ids
        if paused_by:
            pause_goal.paused_by = paused_by
        task_data = json.dumps(extract_values(pause_goal))
        return self._start_task(ExecuteTask.Goal(task_name="system/pause_task", task_data=task_data, source=""))

    def start_resume_task(self, task_ids: list[str]) -> ClientGoalHandle:
        """Starts system/resume_task with given task IDs and returns at once, without waiting for the result."""
        resume_goal = ResumeTasks.Request()
        resume_goal.resumed_tasks = task_ids
        task_data = json.dumps(extract_values(resume_goal))
        return self._start_task(ExecuteTask.Goal(task_name="system/resume_task", task_data=task_data, source=""))

    def execute_cancel_task(self, task_ids: list[str]) -> ExecuteTask.Result:
        """Calls system/cancel_task with given task IDs."""
        return self.start_cancel_task(task_ids).get_result()

    def execute_pause_task(self, task_ids: list[str], paused_by: str | None = None) -> ExecuteTask.Result:
        """Calls system/pause_task with given task IDs."""
        return self.start_pause_task(task_ids, paused_by).get_result()

    def execute_resume_task(self, task_ids: list[str]) -> ExecuteTask.Result:
        """Calls system/resume_task with given task IDs."""
        return self.start_resume_task(task_ids).get_result()

    def get_result_within(self, goal_handle: ClientGoalHandle, timeout: float = 10.0) -> ExecuteTask.Result:
        """Waits for the result of a goal that was started without waiting, for example by start_pause_task()."""
        return self._get_response(goal_handle.get_result_async(), timeout=timeout).result

    def execute_wait_task(self, duration: float) -> ExecuteTask.Result:
        """Calls system/wait with given  time."""
        wait_goal = Wait.Goal(duration=duration)
        task_data = json.dumps(extract_values(wait_goal))
        goal = ExecuteTask.Goal(task_name="system/wait", task_data=task_data, source="")
        goal_handle = self._start_task(goal=goal)
        return goal_handle.get_result()

    def start_wait_task(self, duration: float, task_id: str | None = None) -> ClientGoalHandle:
        """Starts the wait task with given duration and returns the goal handle."""
        if task_id is None:
            task_id = str(uuid.uuid4())
        wait_goal = Wait.Goal(duration=duration)
        task_data = json.dumps(extract_values(wait_goal))
        goal = ExecuteTask.Goal(task_id=task_id, task_name="system/wait", task_data=task_data, source="")
        return self._start_task(goal)

    def run_parallel_tasks(self, goal: PerformInParallel.Goal) -> ClientGoalHandle:
        """Starts the parallel task executor with given goal and returns the goal handle."""
        parallel_task_goal = ExecuteTask.Goal(
            task_name="system/perform_in_parallel", task_data=json.dumps(extract_values(goal)), source="TEST"
        )
        return self._start_task(parallel_task_goal)


class TestTasksNode(Node):  # pylint: disable=too-many-instance-attributes
    """Launches test action servers, each with different behavior or task configuration."""

    def __init__(self) -> None:
        super().__init__("tm_test_tasks_node")
        self.fib_server = create_fib_action_server(node=self, action_name="fibonacci")
        self.fib_server_2 = create_fib_action_server(node=self, action_name="fibonacci_2")
        self.fib_blocking_server = create_fib_action_server(node=self, action_name="fibonacci_blocking")
        self.fib_blocking_server_2 = create_fib_action_server(node=self, action_name="fibonacci_blocking_2")
        self.fib_cancel_on_stop_server = create_fib_action_server(node=self, action_name="fibonacci_cancel_on_stop")
        self.fib_non_cancelable = create_fib_action_server(node=self, action_name="fibonacci_non_cancelable")
        self.fib_blocking_non_cancelable = create_fib_action_server(
            node=self, action_name="fibonacci_blocking_non_cancelable"
        )
        self.fib_succeed_on_cancel = create_fib_action_server(
            node=self, action_name="fibonacci_succeed_on_cancel", on_cancel="succeed"
        )
        self.fib_abort_on_cancel = create_fib_action_server(
            node=self, action_name="fibonacci_abort_on_cancel", on_cancel="abort"
        )
        self.fib_slow_cancel = create_fib_action_server(
            node=self, action_name="fibonacci_slow_cancel", cancel_delay=SLOW_CANCEL_DELAY
        )
        self.fib_slow_accept = create_fib_action_server(
            node=self, action_name="fibonacci_slow_accept", accept_delay=SLOW_ACCEPT_DELAY
        )
        self.fib_slow_accept_blocking = create_fib_action_server(
            node=self, action_name="fibonacci_slow_accept_blocking", accept_delay=SLOW_ACCEPT_DELAY
        )
        self.add_two_ints = create_add_two_ints_service(node=self, service_name="add_two_ints")
        self.add_two_ints_non_blocking = create_add_two_ints_service(
            node=self, service_name="add_two_ints_non_blocking"
        )

        self.fib_non_cancelable.register_cancel_callback(self._cancel_cb)
        self.fib_blocking_non_cancelable.register_cancel_callback(self._cancel_cb)

    @staticmethod
    def _cancel_cb(_goal_handle):
        return CancelResponse.REJECT


class TaskManagerNodeParams:
    """Utility class to easier declare Task Manager parameters."""

    def __init__(self, parallel_executor_cancel_timeout: float = 1.5):
        self._parallel_executor_cancel_timeout = parallel_executor_cancel_timeout
        self._params = []
        self._tasks = []

    def add_task(self, task_specs: TaskSpecs):
        """Adds a new task to parameter list."""
        self._params.extend(
            [
                Parameter(name=f"{task_specs.task_name}.task_name", value=task_specs.task_name),
                Parameter(name=f"{task_specs.task_name}.topic", value=task_specs.topic),
                Parameter(name=f"{task_specs.task_name}.msg_interface", value=task_specs.msg_interface),
                Parameter(name=f"{task_specs.task_name}.blocking", value=task_specs.blocking),
                Parameter(name=f"{task_specs.task_name}.cancel_on_stop", value=task_specs.cancel_on_stop),
                Parameter(name=f"{task_specs.task_name}.cancel_timeout", value=task_specs.cancel_timeout),
            ]
        )
        self._tasks.append(task_specs.task_name)

    def add_fibonacci_task(self, task_name, blocking=False, cancel_on_stop=False):
        """Adds a new fibonacci task to parameter list."""
        self.add_task(
            TaskSpecs(
                task_name=task_name,
                topic=f"/{task_name}",
                msg_interface="example_interfaces.action.Fibonacci",
                task_server_type=TaskServerType.ACTION,
                blocking=blocking,
                cancel_on_stop=cancel_on_stop,
            )
        )

    def add_service_task_add_two_ints(self, task_name, blocking=False):
        """Adds a new 'add two ints' service task to parameter list."""
        self.add_task(
            TaskSpecs(
                task_name=task_name,
                topic=f"/{task_name}",
                msg_interface="example_interfaces.srv.AddTwoInts",
                task_server_type=TaskServerType.SERVICE,
                blocking=blocking,
                cancel_on_stop=False,
                cancel_timeout=1.5,
            )
        )

    def get_params(self):
        """Sets and returns the Task Manager parameters.

        Should be called only ONCE per test run.
        """
        self._params.append(Parameter(name="tasks", value=self._tasks))
        self._params.append(Parameter(name="enable_task_servers", value=True))
        self._params.append(
            Parameter(name="parallel_executor_task.cancel_timeout", value=self._parallel_executor_cancel_timeout)
        )
        self._params.append(Parameter(name="default_cancel_timeout", value=2.0))
        return self._params


def create_fibonacci_task_goal(
    task_id: str | None = None,
    task_name: str = "fibonacci",
    goal: Fibonacci.Goal | None = None,
    run_time_secs: int = 0,
) -> ExecuteTask.Goal:
    """Populates ExecuteTask goal for Fibonacci task based on given arguments."""
    if task_id is None:
        task_id = str(uuid.uuid4())

    if goal is None:
        goal = Fibonacci.Goal()
        goal.order = run_time_secs

    goal_dict = json.dumps(extract_values(goal))

    return ExecuteTask.Goal(task_id=task_id, task_name=task_name, task_data=goal_dict, source="CLOUD")


def parallel_subtask(task_id: str, subtasks: list[SubtaskGoal]) -> SubtaskGoal:
    """SubtaskGoal that runs the given subtasks in a system/perform_in_parallel, to be used as a Mission subtask."""
    return SubtaskGoal(
        task_id=task_id,
        task_name="system/perform_in_parallel",
        task_data=json.dumps(extract_values(PerformInParallel.Goal(subtasks=subtasks))),
    )


def create_add_two_ints_task_goal(
    task_id: str | None = None,
    task_name: str = "add_two_ints",
    run_time_secs: int = 0,
    request: AddTwoInts.Request | None = None,
):
    """Populates AddTwoInts request based on given arguments."""
    if task_id is None:
        task_id = str(uuid.uuid4())

    if request is None:
        request = AddTwoInts.Request(a=0, b=run_time_secs)

    add_two_ints_goal = json.dumps(extract_values(request))

    return ExecuteTask.Goal(task_id=task_id, task_name=task_name, task_data=add_two_ints_goal, source="CLOUD")
