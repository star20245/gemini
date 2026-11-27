package com.demo.kb;
public class AssistantController {
    public Object detail(Long id) {
        return assistantDao.selectDetail(id);
    }
    public Object save(Object req) {
        return assistantDao.insertConfig(req);
    }
}
