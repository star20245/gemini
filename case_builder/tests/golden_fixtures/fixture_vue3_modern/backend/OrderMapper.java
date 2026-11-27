package com.demo.order.mapper;
public interface OrderMapper extends BaseMapper<OrderEntity> {
    int insert(Object req);
}
