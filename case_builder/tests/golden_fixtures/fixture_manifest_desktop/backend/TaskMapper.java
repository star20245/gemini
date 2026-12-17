package com.demo.task.mapper;
public interface TaskMapper extends BaseMapper<TaskEntity> {
    Object selectList(Object req);
    int insert(Object req);
    int updateStatus(String taskId);
}
