package com.demo.client;
public class TaskListCtrl {
    public Object onQuery(Object cond) {
        return httpClient.post("/tasks/query", cond);
    }
    public void onReset() {}
}
