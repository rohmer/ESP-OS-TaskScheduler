#include "espos/TaskScheduler.h"

#include <cstring>

namespace espos {
namespace {

constexpr EventBits_t stop_bit = 1U;
constexpr EventBits_t completed_bit = 1U << 1;

class Lock final {
public:
    explicit Lock(SemaphoreHandle_t mutex) : mutex_(mutex)
    {
        while (xSemaphoreTake(mutex_, portMAX_DELAY) != pdTRUE) { }
    }

    ~Lock() { xSemaphoreGive(mutex_); }

    Lock(const Lock&) = delete;
    Lock& operator=(const Lock&) = delete;

private:
    SemaphoreHandle_t mutex_;
};

}  // namespace

bool TaskContext::stop_requested() const
{
    return (xEventGroupGetBits(events_) & stop_bit) != 0;
}

bool TaskContext::delay(TickType_t ticks) const
{
    if (ticks == 0) {
        taskYIELD();
        return !stop_requested();
    }
    const auto bits = xEventGroupWaitBits(events_, stop_bit, pdFALSE, pdTRUE, ticks);
    return (bits & stop_bit) == 0;
}

TaskScheduler& TaskScheduler::instance()
{
    static TaskScheduler scheduler;
    return scheduler;
}

TaskScheduler::TaskScheduler() : mutex_(xSemaphoreCreateMutexStatic(&mutex_storage_))
{
    for (auto& task : tasks_) task.events = xEventGroupCreateStatic(&task.event_storage);
}

esp_err_t TaskScheduler::create(const TaskOptions& options, TaskFunction function, void* argument, TaskId& id)
{
    return start(options, 0, function, argument, id);
}

esp_err_t TaskScheduler::schedule_periodic(const TaskOptions& options, TickType_t period,
                                         TaskFunction function, void* argument, TaskId& id)
{
    if (period == 0 || period == portMAX_DELAY) {
        id = invalid_task_id;
        return ESP_ERR_INVALID_ARG;
    }
    return start(options, period, function, argument, id);
}

esp_err_t TaskScheduler::start(const TaskOptions& options, TickType_t period,
                             TaskFunction function, void* argument, TaskId& id)
{
    id = invalid_task_id;
    if (function == nullptr || options.name == nullptr || options.name[0] == '\0' ||
        options.stack_bytes < configMINIMAL_STACK_SIZE || options.priority >= configMAX_PRIORITIES ||
        (options.core != tskNO_AFFINITY && (options.core < 0 || options.core >= configNUMBER_OF_CORES))) {
        return ESP_ERR_INVALID_ARG;
    }
    const auto name_length = std::strlen(options.name);
    if (name_length >= configMAX_TASK_NAME_LEN) return ESP_ERR_INVALID_ARG;

    Lock lock(mutex_);
    TaskRecord* available = nullptr;
    for (auto& task : tasks_) {
        if (task.info.id == invalid_task_id) {
            available = &task;
            break;
        }
    }
    if (available == nullptr) return ESP_ERR_NO_MEM;
    if (next_id_ == invalid_task_id) return ESP_ERR_INVALID_STATE;

    auto& task = *available;
    task.info.id = next_id_++;
    std::memcpy(task.info.name, options.name, name_length + 1);
    task.info.state = TaskState::Running;
    task.info.stack_bytes = options.stack_bytes;
    task.info.priority = options.priority;
    task.info.core = options.core;
    task.info.period = period;
    task.function = function;
    task.argument = argument;
    xEventGroupClearBits(task.events, stop_bit | completed_bit);

    // The mutex keeps the new task from observing its record before the
    // native handle and output ID have both been published.
    const auto result = xTaskCreatePinnedToCore(run, task.info.name, options.stack_bytes, &task,
                                               options.priority, &task.native, options.core);
    if (result != pdPASS) {
        task.info = {};
        task.function = nullptr;
        task.argument = nullptr;
        task.native = nullptr;
        return ESP_ERR_NO_MEM;
    }
    id = task.info.id;
    return ESP_OK;
}

TaskScheduler::TaskRecord* TaskScheduler::find(TaskId id)
{
    for (auto& task : tasks_) {
        if (id != invalid_task_id && task.info.id == id) return &task;
    }
    return nullptr;
}

const TaskScheduler::TaskRecord* TaskScheduler::find(TaskId id) const
{
    for (const auto& task : tasks_) {
        if (id != invalid_task_id && task.info.id == id) return &task;
    }
    return nullptr;
}

void TaskScheduler::run(void* parameter)
{
    auto& scheduler = instance();
    auto& task = *static_cast<TaskRecord*>(parameter);
    TaskFunction function;
    void* argument;
    TaskId id;
    TickType_t period;
    {
        Lock lock(scheduler.mutex_);
        function = task.function;
        argument = task.argument;
        id = task.info.id;
        period = task.info.period;
    }

    TaskContext context(id, task.events);
    auto scheduled = xTaskGetTickCount();
    while (!context.stop_requested()) {
        function(context, argument);
        {
            Lock lock(scheduler.mutex_);
            ++task.info.executions;
        }
        if (period == 0 || context.stop_requested()) break;
        const auto now = xTaskGetTickCount();
        const TickType_t elapsed = now - scheduled;
        const TickType_t wait = period - elapsed % period;
        scheduled = now + wait;
        if (!context.delay(wait)) break;
    }

    {
        Lock lock(scheduler.mutex_);
        task.info.state = TaskState::Completed;
        task.native = nullptr;
        xEventGroupSetBits(task.events, completed_bit);
    }
    vTaskDelete(nullptr);
}

esp_err_t TaskScheduler::request_stop(TaskId id)
{
    Lock lock(mutex_);
    auto* task = find(id);
    if (task == nullptr) return ESP_ERR_NOT_FOUND;
    if (task->info.state == TaskState::Completed) return ESP_OK;
    task->info.state = TaskState::StopRequested;
    xEventGroupSetBits(task->events, stop_bit);
    return ESP_OK;
}

esp_err_t TaskScheduler::join(TaskId id, TickType_t timeout)
{
    TaskRecord* task;
    {
        Lock lock(mutex_);
        task = find(id);
        if (task == nullptr) return ESP_ERR_NOT_FOUND;
        if (task->native == xTaskGetCurrentTaskHandle()) return ESP_ERR_INVALID_STATE;
        if (task->info.state == TaskState::Completed) return ESP_OK;
        ++task->joiners;
    }

    xEventGroupWaitBits(task->events, completed_bit, pdFALSE, pdTRUE, timeout);
    Lock lock(mutex_);
    --task->joiners;
    return task->info.state == TaskState::Completed ? ESP_OK : ESP_ERR_TIMEOUT;
}

esp_err_t TaskScheduler::release(TaskId id)
{
    Lock lock(mutex_);
    auto* task = find(id);
    if (task == nullptr) return ESP_ERR_NOT_FOUND;
    if (task->info.state != TaskState::Completed || task->joiners != 0) return ESP_ERR_INVALID_STATE;
    task->info = {};
    task->function = nullptr;
    task->argument = nullptr;
    return ESP_OK;
}

esp_err_t TaskScheduler::set_priority(TaskId id, UBaseType_t priority)
{
    if (priority >= configMAX_PRIORITIES) return ESP_ERR_INVALID_ARG;
    Lock lock(mutex_);
    auto* task = find(id);
    if (task == nullptr) return ESP_ERR_NOT_FOUND;
    if (task->info.state == TaskState::Completed) return ESP_ERR_INVALID_STATE;
    task->info.priority = priority;
    vTaskPrioritySet(task->native, priority);
    return ESP_OK;
}

esp_err_t TaskScheduler::get_info(TaskId id, TaskInfo& output) const
{
    Lock lock(mutex_);
    const auto* task = find(id);
    if (task == nullptr) return ESP_ERR_NOT_FOUND;
    output = task->info;
    return ESP_OK;
}

std::size_t TaskScheduler::snapshot(TaskInfo* output, std::size_t output_capacity) const
{
    Lock lock(mutex_);
    std::size_t count = 0;
    for (const auto& task : tasks_) {
        if (task.info.id == invalid_task_id) continue;
        if (output != nullptr && count < output_capacity) output[count] = task.info;
        ++count;
    }
    return count;
}

}  // namespace espos
