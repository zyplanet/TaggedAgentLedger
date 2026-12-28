$ python demo_step   # memory_add x3 + memory_search (clean temp db)

memory_add('preference', tags=['project:demo', 'profile:dev']) -> id=dd03f13dc43f44bc9ee2fe94f5241dd6
memory_add('fact', tags=['project:demo']) -> id=46c97d3f93554d7fbd5f2239b8cdada0
memory_add('procedure', tags=['project:demo']) -> id=ace9905cb19d4135bd10cef02fa4270d

memory_search('我平时怎么跑训练的') -> count=3 deadline_hit=False warm_ready=True duration_ms=0.796
  [project] score=1.20 coverage=0.16 kind=preference text=训练偏好：用 WSL 跑训练，日志放 ~/train/logs
  [project] score=0.13 coverage=0.02 kind=fact text=训练脚本入口：python train.py --config configs/
  [project] score=0.13 coverage=0.02 kind=procedure text=起训练前先 source ~/venv/bin/activate，再 expor

tables: ['archive_watermark', 'graveyard', 'injection_ledger', 'memories', 'sqlite_sequence', 'tombstone']
