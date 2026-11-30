# ESPOS TaskScheduler

For recurring interval and UTC calendar jobs, use the built-in
[cron scheduler](../../docs/cron-scheduler.md), which starts on core 0 during
boot and shares a bounded worker pool. `TaskScheduler` below manages independent
FreeRTOS tasks with their own stacks and priorities.

`TaskScheduler` manages named tasks through ESP-IDF's FreeRTOS kernel. Tasks use native priorities, preemption, time slicing, and optional CPU core affinity. The component supports callbacks that run once, periodic callbacks, cooperative cancellation, completion waits, and status snapshots. [ESP-IDF FreeRTOS scheduling](https://docs.espressif.com/projects/esp-idf/en/stable/esp32p4/api-reference/system/freertos_idf.html)

Add `task_scheduler` to the calling component's `REQUIRES` or `PRIV_REQUIRES`, then include `espos/TaskScheduler.h`. Call its API from application tasks after FreeRTOS has started. ESP-IDF starts the kernel before `app_main()`.

```cpp
#include "espos/TaskScheduler.h"
#include "esp_log.h"

void sample(espos::TaskContext& task, void*)
{
    ESP_LOGI("sample", "task %llu", static_cast<unsigned long long>(task.id()));
}

espos::TaskId start_sampling()
{
    espos::TaskOptions options;
    options.name = "sample";
    options.stack_bytes = 4096;
    options.priority = tskIDLE_PRIORITY + 1;

    espos::TaskId id;
    auto& scheduler = espos::TaskScheduler::instance();
    if (scheduler.schedule_periodic(options, pdMS_TO_TICKS(1000), sample, nullptr, id) != ESP_OK) {
        ESP_LOGE("sample", "Could not start sampling");
        return espos::invalid_task_id;
    }

    return id;
}
```

Use `create()` with the same arguments except the period for a callback that runs once. A long-running callback can use `while (task.delay(pdMS_TO_TICKS(100)))` to wait between work items and return when stopped. `delay(0)` yields, and `delay(portMAX_DELAY)` waits until stopping is requested. The scheduler uses event groups for cancellation and completion, so task notifications remain available to callbacks.

`stack_bytes` is measured in bytes and must be at least `configMINIMAL_STACK_SIZE`. Size it for the callback's work. `core` defaults to `tskNO_AFFINITY`, or can select an available core starting at zero. Set `priority` below `configMAX_PRIORITIES`. Names must fit in `configMAX_TASK_NAME_LEN`, including the terminator. The scheduler copies the name. Duplicate names are supported, and task IDs identify individual records.

Periodic callbacks run immediately, then wait for their next interval. Overruns skip missed intervals. Periods and timeouts are FreeRTOS ticks. Choose periods of at least one tick. A periodic task's own `TaskContext::delay()` contributes to its execution time.

```cpp
void stop_task(espos::TaskId id)
{
    auto& scheduler = espos::TaskScheduler::instance();
    if (scheduler.request_stop(id) != ESP_OK) return;
    if (scheduler.join(id, pdMS_TO_TICKS(2000)) == ESP_OK) {
        scheduler.release(id);
    }
}
```

`request_stop()` wakes `TaskContext::delay()`. Callbacks should check `stop_requested()` between long operations and return so the scheduler can record completion and delete the native task. A stop request takes effect when a callback checks the context or returns from its current operation. Borrowed callback arguments must stay alive until `join()` succeeds.

`join()` supports multiple callers, returns `ESP_ERR_TIMEOUT` when the task is still active, and rejects joining the calling task itself. A timeout leaves the task record available for another wait. `release()` reuses the slot after completion and after active joins finish. It returns `ESP_ERR_INVALID_STATE` while work or joins are still active. Released IDs return `ESP_ERR_NOT_FOUND` and are never assigned to another task.

`get_info()` and `snapshot()` report each task's lifecycle state, configured priority, core, stack size, period, and completed callback count. `Running` covers a live task while ready, executing, or waiting. `snapshot()` returns the number of registered records and copies as many as fit in the supplied buffer. `snapshot(nullptr, 0)` queries that count.

The registry defaults to 16 task records, including completed tasks awaiting release. Adjust **ESPOS task scheduler → Maximum registered tasks** in `idf.py menuconfig` or set `CONFIG_ESPOS_TASK_SCHEDULER_CAPACITY`. Registry and synchronization storage are static. FreeRTOS allocates task stacks and control blocks at creation and reclaims them through its normal task-deletion path. A full registry or failed native task allocation returns `ESP_ERR_NO_MEM`.

The keyboard startup task and optional trie benchmark use this scheduler. The keyboard releases its LVGL resources when stopping completes.
