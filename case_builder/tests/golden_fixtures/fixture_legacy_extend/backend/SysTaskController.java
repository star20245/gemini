package com.demo.sys;
public class SysTaskController {
    public Object save(Object req) {
        return taskDao.insertTask(req);
    }
}
