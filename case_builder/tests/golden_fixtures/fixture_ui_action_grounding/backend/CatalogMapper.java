package com.demo.catalog.mapper;
public interface CatalogMapper extends BaseMapper<CatalogEntity> {
    Object selectList(Object req);
    int insert(Object req);
    Object selectStats();
}
