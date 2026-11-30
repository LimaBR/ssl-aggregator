#pragma once
#include <algorithm>
#include <atomic>
#include <chrono>
#include <deque>
#include <filesystem>
#include <fstream>
#include <functional>
#include <memory>
#include <print>
#include <string>
#include <thread>

#include <pqxx/pqxx>

#include "common/blocking_queue.hpp"

namespace drone {

// Batch writer for one drone.* table that tolerates a database that is temporarily
// unavailable (dji-relay NFR4, spec 8.2): no row is dropped.
//
// Same batching as libcommon's BatchWriter (flush at `batch_size` rows or after
// `max_latency`, plain multi-row INSERT, no ON CONFLICT), plus:
// - when a flush fails, the rows stay in memory (already formatted as VALUES tuples)
//   and the flush is retried with a growing interval (0.5 s doubling up to 10 s);
// - beyond `max_pending` rows, the oldest are written to `<spill_dir>/<table>.sql`
//   as INSERT statements, loadable later with `psql -f`; the same happens to what is
//   still pending when the logger stops with the database down.
//
// The other loggers keep libcommon's BatchWriter unchanged.
template <typename Row>
class DbWriter {
public:
    using Formatter = std::function<std::string(const Row&)>;
    using Clock = std::chrono::steady_clock;

    DbWriter(std::string conninfo, std::string table, std::string columns_csv, Formatter fmt,
             std::size_t batch_size, std::chrono::milliseconds max_latency, std::size_t max_pending,
             std::filesystem::path spill_dir)
        : conninfo_(std::move(conninfo)),
          table_(std::move(table)),
          columns_csv_(std::move(columns_csv)),
          fmt_(std::move(fmt)),
          batch_size_(std::max<std::size_t>(1, batch_size)),
          max_latency_(max_latency),
          max_pending_(std::max<std::size_t>(batch_size_, max_pending)),
          spill_dir_(std::move(spill_dir)) {}

    // Runs on the DB worker thread until `stop` is set and everything is written or spilled.
    void run(common::BlockingQueue<Row>& queue, std::atomic<bool>& stop) {
        auto last_flush = Clock::now();
        while (true) {
            Row row;
            const bool got = queue.wait_pop(row, std::chrono::milliseconds(50));
            if (got) push(fmt_(row));

            const auto now = Clock::now();
            if (db_ok_) {
                const bool full = pending_.size() >= batch_size_;
                const bool aged = !pending_.empty() && now - last_flush >= max_latency_;
                if (full || aged) {
                    flush_some(now);
                    last_flush = now;
                }
            } else if (now >= next_try_) {
                // Catching up: larger chunks until the backlog is gone.
                while (!pending_.empty() && flush_some(now, kCatchUpChunk)) {
                }
                last_flush = now;
            }
            while (pending_.size() > max_pending_) spill(kCatchUpChunk);
            pending_rows_.store(pending_.size());

            if (stop.load() && !got) {
                while (queue.wait_pop(row, std::chrono::milliseconds(0))) push(fmt_(row));
                finish();
                break;
            }
        }
    }

    // For the health line (read from the main thread).
    std::size_t pending() const { return pending_rows_.load(); }
    std::size_t spilled() const { return spilled_rows_.load(); }
    // Seconds the database has been unavailable for this table, 0 when it is fine.
    double down_s() const {
        const auto since = down_since_ns_.load();
        if (since == 0) return 0;
        return (now_ns(Clock::now()) - since) / 1e9;
    }

private:
    static constexpr std::size_t kCatchUpChunk = 1000;
    static constexpr auto kRetryMin = std::chrono::milliseconds(500);
    static constexpr auto kRetryMax = std::chrono::milliseconds(10000);

    static long long now_ns(Clock::time_point t) {
        return std::chrono::duration_cast<std::chrono::nanoseconds>(t.time_since_epoch()).count();
    }

    void push(std::string tuple) { pending_.push_back(std::move(tuple)); }

    std::string insert_sql(std::size_t n) const {
        std::string sql = "INSERT INTO " + table_ + " (" + columns_csv_ + ") VALUES ";
        for (std::size_t i = 0; i < n; ++i) {
            if (i) sql += ',';
            sql += pending_[i];
        }
        sql += ';';
        return sql;
    }

    // Writes up to `limit` (default batch_size) pending rows. Returns true on success.
    bool flush_some(Clock::time_point now, std::size_t limit = 0) {
        const std::size_t n = std::min(pending_.size(), limit ? limit : batch_size_);
        if (n == 0) return true;
        try {
            if (!conn_ || !conn_->is_open()) conn_ = std::make_unique<pqxx::connection>(conninfo_);
            pqxx::work tx{*conn_};
            tx.exec(insert_sql(n));
            tx.commit();
        } catch (const std::exception& e) {
            conn_.reset();
            if (db_ok_) {
                db_ok_ = false;
                down_since_ns_.store(now_ns(now));
                retry_ = kRetryMin;
                std::println(stderr, "[db] {}: write failed, keeping rows and retrying: {}", table_, e.what());
            }
            next_try_ = now + retry_;
            retry_ = std::min(retry_ * 2, std::chrono::duration_cast<std::chrono::milliseconds>(kRetryMax));
            return false;
        }
        pending_.erase(pending_.begin(), pending_.begin() + static_cast<std::ptrdiff_t>(n));
        if (!db_ok_) {
            db_ok_ = true;
            std::println(stderr, "[db] {}: database back after {:.1f} s, {} rows still pending", table_, down_s(),
                         pending_.size());
            down_since_ns_.store(0);
        }
        return true;
    }

    // Moves the oldest `n` pending rows to the spill file as one INSERT statement.
    void spill(std::size_t n) {
        n = std::min(n, pending_.size());
        if (n == 0) return;
        if (!spill_) {
            std::filesystem::create_directories(spill_dir_);
            spill_path_ = spill_dir_ / (table_ + ".sql");
            spill_ = std::make_unique<std::ofstream>(spill_path_, std::ios::app);
            std::println(stderr, "[db] {}: spilling rows to {} (load later with psql -f)", table_,
                         spill_path_.string());
        }
        *spill_ << insert_sql(n) << '\n';
        spill_->flush();
        pending_.erase(pending_.begin(), pending_.begin() + static_cast<std::ptrdiff_t>(n));
        spilled_rows_.fetch_add(n);
    }

    // At stop: a last try at the database (about 3 s), then everything left is spilled.
    void finish() {
        const auto deadline = Clock::now() + std::chrono::seconds(3);
        while (!pending_.empty() && Clock::now() < deadline) {
            if (!flush_some(Clock::now(), kCatchUpChunk))
                std::this_thread::sleep_for(std::chrono::milliseconds(500));
        }
        while (!pending_.empty()) spill(kCatchUpChunk);
        pending_rows_.store(0);
        if (spilled_rows_.load() > 0)
            std::println(stderr, "[db] {}: {} rows in {} (load with psql -f)", table_, spilled_rows_.load(),
                         spill_path_.string());
    }

    std::string conninfo_;
    std::string table_;
    std::string columns_csv_;
    Formatter fmt_;
    std::size_t batch_size_;
    std::chrono::milliseconds max_latency_;
    std::size_t max_pending_;
    std::filesystem::path spill_dir_;

    std::unique_ptr<pqxx::connection> conn_;
    std::deque<std::string> pending_;
    bool db_ok_ = true;
    Clock::time_point next_try_{};
    std::chrono::milliseconds retry_ = kRetryMin;
    std::unique_ptr<std::ofstream> spill_;
    std::filesystem::path spill_path_;

    std::atomic<std::size_t> pending_rows_{0};
    std::atomic<std::size_t> spilled_rows_{0};
    std::atomic<long long> down_since_ns_{0};
};

}  // namespace drone
