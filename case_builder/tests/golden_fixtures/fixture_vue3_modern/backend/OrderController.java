package com.demo.order;
public class OrderController {
    public Object submit(Object req) {
        return orderMapper.insert(req);
    }
}
