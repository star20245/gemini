package com.demo.client;
public class TaskUploadCtrl {
    public Object onUploadDir(Object req) {
        return httpClient.post(ApiPaths.START_TRANSFER, req);
    }
    public Object onCancel(String taskId) {
        return httpClient.post("/tasks/cancel", taskId);
    }
}
