package com.demo.catalog;
public class CatalogController {
    public Object list(Object req) {
        return catalogMapper.selectList(req);
    }
    public Object create(Object req) {
        return catalogMapper.insert(req);
    }
    public Object deadStats() {
        return catalogMapper.selectStats();
    }
}
