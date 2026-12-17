package com.demo.task;
public class TaskController {
    public Object query(Object req) {
        return taskMapper.selectList(req);
    }
    public Object startTransfer(Object req) {
        return taskMapper.insert(req);
    }
    public Object cancel(String taskId) {
        return taskMapper.updateStatus(taskId);
    }
}
