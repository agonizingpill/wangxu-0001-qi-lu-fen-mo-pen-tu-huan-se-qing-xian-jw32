"""Set up the Vela booth and reference coupons without replacing recorded work."""
from domain.calibration_history import samples


def seed(conn):
    conn.execute(
        """
        INSERT INTO coating_lines(code,booth,mounted_color) VALUES
            ('LINE-V7','Vela 车间南侧喷房','graphite'), ('LINE-V8','Vela 车间北侧喷房','teal')
        ON CONFLICT (code) DO NOTHING
        """
    )
    conn.execute(
        """
        INSERT INTO powder_extractors(code,name,shift_start,shift_end,timezone)
        VALUES ('EX-01','Vela 车间共用抽粉机','08:00:00','17:00:00','Asia/Shanghai')
        ON CONFLICT (code) DO NOTHING
        """
    )
    with conn.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO pigment_history(sample_id,previous_color,target_color,purge_seconds,specks,
                color_delta,residue_mg,contaminated)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (sample_id) DO NOTHING
            """,
            samples(),
        )
