$ python demo_step   # memory_add x3 + memory_search (clean temp db)

memory_add('preference', tags=['project:demo', 'profile:dev']) -> id=0400f80506e444e4bbd9fac36c76b5d4
memory_add('fact', tags=['project:demo']) -> id=207ed7f0ea6a4f5c9697d252d92f92b2
memory_add('procedure', tags=['project:demo']) -> id=ab6632dc3bc64eabb0e5eccce1c842ad

memory_search('我平时怎么跑训练的') -> count=3 deadline_hit=False warm_ready=True duration_ms=0.797
  [project] score=1.20 coverage=0.16 kind=preference text=训练偏好：用 WSL 跑训练，日志放 ~/train/logs
  [project] score=0.13 coverage=0.02 kind=fact text=训练脚本入口：python train.py --config configs/
  [project] score=0.13 coverage=0.02 kind=procedure text=起训练前先 source ~/venv/bin/activate，再 expor

tables: ['archive_watermark', 'graveyard', 'injection_ledger', 'memories', 'sqlite_sequence', 'tombstone']
