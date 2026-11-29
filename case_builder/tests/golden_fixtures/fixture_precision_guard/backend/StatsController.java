package com.demo.stats;
@RestController
@RequestMapping("/api/stats")
public class StatsController {
    @GetMapping("/summary")
    public Object summary() {
        return statsMapper.selectSummary();
    }
}
