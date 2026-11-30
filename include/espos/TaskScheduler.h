#pragma once

#include <array>
#include <cstddef>
#include <cstdint>

#include "sdkconfig.h"
#include "esp_err.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

namespace espos {

using TaskId = std::uint64_t;
inline constexpr TaskId invalid_task_id = 0;

enum class TaskState { Running, StopRequested, Completed };

struct TaskOptions {
    const char* name = nullptr;
    // At least configMINIMAL_STACK_SIZE bytes, sized for the callback's work.
    std::uint32_t stack_bytes = 4096;
    UBaseType_t priority = tskIDLE_PRIORITY + 1;
    BaseType_t core = tskNO_AFFINITY;
};

struct TaskInfo {
    TaskId id = invalid_task_id;
    char name[configMAX_TASK_NAME_LEN]{};
    TaskState state = TaskState::Completed;
    std::uint32_t stack_bytes = 0;
    UBaseType_t priority = 0;
    BaseType_t core = tskNO_AFFINITY;
    TickType_t period = 0;
    std::uint64_t executions = 0;
};

class TaskScheduler;

// The context belongs to one invocation and must not be retained by callers.
class TaskContext final {
public:
    TaskContext(const TaskContext&) = delete;
    TaskContext& operator=(const TaskContext&) = delete;

    TaskId id() const noexcept { return id_; }
    bool stop_requested() const;

    // Uses FreeRTOS ticks. Returns false as soon as stopping is requested.
    // A zero delay yields to ready tasks. portMAX_DELAY waits until stopped.
    bool delay(TickType_t ticks) const;

private:
    friend class TaskScheduler;
    TaskContext(TaskId id, EventGroupHandle_t events) : id_(id), events_(events) { }

    TaskId id_;
    EventGroupHandle_t events_;
};

using TaskFunction = void (*)(TaskContext& task, void* argument);

class TaskScheduler final {
public:
    static constexpr std::size_t capacity = CONFIG_ESPOS_TASK_SCHEDULER_CAPACITY;

    // Available from application tasks after ESP-IDF starts FreeRTOS.
    static TaskScheduler& instance();

    // The scheduler copies the name. The callback and its borrowed argument
    // must remain valid until join succeeds. Callbacks finish by returning
    // normally, allowing the scheduler to own native task deletion.
    // A successful call writes the task ID. Failure writes invalid_task_id.
    esp_err_t create(const TaskOptions& options, TaskFunction function, void* argument, TaskId& id);

    // Runs immediately, then at the requested tick interval. Missed intervals
    // are skipped. Zero and portMAX_DELAY are invalid periods.
    esp_err_t schedule_periodic(const TaskOptions& options, TickType_t period,
                               TaskFunction function, void* argument, TaskId& id);

    // Stopping is cooperative and wakes TaskContext::delay immediately.
    esp_err_t request_stop(TaskId id);
    esp_err_t join(TaskId id, TickType_t timeout = portMAX_DELAY);

    // Releases a completed record. Active joins must finish first. Later
    // tasks get new IDs, so an old ID cannot address a reused slot.
    esp_err_t release(TaskId id);
    esp_err_t set_priority(TaskId id, UBaseType_t priority);
    esp_err_t get_info(TaskId id, TaskInfo& output) const;

    // Returns the total number of records and copies up to output_capacity.
    // Passing nullptr and zero queries the current count.
    std::size_t snapshot(TaskInfo* output, std::size_t output_capacity) const;

    TaskScheduler(const TaskScheduler&) = delete;
    TaskScheduler& operator=(const TaskScheduler&) = delete;

private:
    struct TaskRecord {
        TaskInfo info;
        TaskFunction function = nullptr;
        void* argument = nullptr;
        TaskHandle_t native = nullptr;
        std::size_t joiners = 0;
        StaticEventGroup_t event_storage{};
        EventGroupHandle_t events = nullptr;
    };

    TaskScheduler();
    ~TaskScheduler() = default;

    esp_err_t start(const TaskOptions& options, TickType_t period,
                    TaskFunction function, void* argument, TaskId& id);
    TaskRecord* find(TaskId id);
    const TaskRecord* find(TaskId id) const;
    static void run(void* parameter);

    StaticSemaphore_t mutex_storage_{};
    SemaphoreHandle_t mutex_;
    std::array<TaskRecord, capacity> tasks_{};
    TaskId next_id_ = 1;
};

}  // namespace espos
