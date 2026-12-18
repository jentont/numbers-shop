"""Run from the repository root with python -m tools.test_repeat."""
import asyncio
import db


async def test_guard():
    await db.init(':memory:')
    try:
        for i in [1,2]:
            await db.touch_user(i)
        async def sale(i, item, phone, price=100):
            oid = await db.create_order(i,'live',item,'',0,price)
            ok = await db.finish_order(oid,phone,'dummy',{})
            return oid,ok
        pair = await asyncio.gather(sale(1,1,'+1 (202) 555-0101'),sale(2,2,'0012025550101'))
        assert sum(ok for _,ok in pair)==1
        oid = next(i for i,ok in pair if not ok)
        row = await db.get_order(oid)
        assert row['status']=='refunded' and not row['phone'] and not row['password']
        assert not await db.finish_order(oid,'','',{})
        assert (await db.get_user(row['user_id']))['kop']==100
        assert len(await db.all_('SELECT * FROM ledger'))==1
        assert not (await sale(1,1,'',0))[1]
        assert (await sale(1,3,'+12025550102'))[1]
        assert (await sale(1,4,'+12025550103'))[1]
        assert len(await db.all_('SELECT * FROM ledger'))==1
        print("OK")
    finally:
        await db.close()


if __name__ == '__main__':
    asyncio.run(test_guard())
