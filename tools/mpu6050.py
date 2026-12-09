from machine import I2C

# MPU6050 寄存器
REG_PWR_MGMT_1 = 0x6B      # 电源管理，写 0 唤醒
REG_ACCEL_CONFIG = 0x1C    # 加速度量程配置
REG_GYRO_CONFIG = 0x1B     # 陀螺仪量程配置

# ★ 关键：必须配置±8g 量程
#   MPU6050 上电默认是 ±2g（灵敏度 16384 LSB/g）。
#   跌倒检测的撞击阈值是 2.5g，而 ±2g 量程下读数最大只有 2.0g，
#   会被硬生生削平（饱和），导致「撞击永远达不到阈值」→ 永远不报警。
#   设为 ±8g 后灵敏度为 4096 LSB/g，最高可测 8g，足够覆盖跌倒冲击。
ACCEL_RANGE_8G = 0x10
ACCEL_LSB_PER_G = 4096.0

# 陀螺仪 ±250°/s（预留，本项目的跌倒判定只用到加速度）
GYRO_RANGE_250 = 0x00
GYRO_LSB_PER_DPS = 131.0


class MPU6050:
    def __init__(self, i2c, addr=0x68, accel_range=ACCEL_RANGE_8G):
        self.i2c = i2c
        self.addr = addr
        self.lsb_per_g = ACCEL_LSB_PER_G if accel_range == ACCEL_RANGE_8G else 16384.0
        # 唤醒 MPU6050（把电源管理寄存器写 0）
        self.i2c.writeto(self.addr, bytearray([REG_PWR_MGMT_1, 0x00]))
        # 配置量程（这一步原来漏了，是必须的）
        self.i2c.writeto(self.addr, bytearray([REG_ACCEL_CONFIG, accel_range]))
        self.i2c.writeto(self.addr, bytearray([REG_GYRO_CONFIG, GYRO_RANGE_250]))

    def _read_regs(self, reg, length):
        self.i2c.writeto(self.addr, bytearray([reg]))
        return self.i2c.readfrom(self.addr, length)

    def _int16(self, high, low):
        value = (high << 8) | low
        if value & 0x8000:
            value -= 0x10000
        return value

    def get_values(self):
        """返回原始值（加速度为 LSB，温度为摄氏度）"""
        data = self._read_regs(0x3B, 14)
        accel_x = self._int16(data[0], data[1])
        accel_y = self._int16(data[2], data[3])
        accel_z = self._int16(data[4], data[5])
        temp = self._int16(data[6], data[7])
        gyro_x = self._int16(data[8], data[9])
        gyro_y = self._int16(data[10], data[11])
        gyro_z = self._int16(data[12], data[13])
        return {
            'accel_x': accel_x,
            'accel_y': accel_y,
            'accel_z': accel_z,
            'gyro_x': gyro_x,
            'gyro_y': gyro_y,
            'gyro_z': gyro_z,
            'temperature': temp / 340.0 + 36.53
        }

    def get_accel_g(self):
        """返回以 g 为单位的加速度 (ax, ay, az) —— 跌倒检测直接用这个"""
        v = self.get_values()
        return (v['accel_x'] / self.lsb_per_g,
                v['accel_y'] / self.lsb_per_g,
                v['accel_z'] / self.lsb_per_g)

    def get_accel_mag(self):
        """返回合加速度大小 |a|（g），静止时应约等于 1.0"""
        ax, ay, az = self.get_accel_g()
        return (ax * ax + ay * ay + az * az) ** 0.5
