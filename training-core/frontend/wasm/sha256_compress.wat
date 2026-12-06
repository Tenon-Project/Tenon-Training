(module
  (memory (export "memory") 1)

  ;; SHA-256 round constants as little-endian u32 values.
  (data (i32.const 4096) "\98\2f\8a\42\91\44\37\71\cf\fb\c0\b5\a5\db\b5\e9\5b\c2\56\39\f1\11\f1\59\a4\82\3f\92\d5\5e\1c\ab\98\aa\07\d8\01\5b\83\12\be\85\31\24\c3\7d\0c\55\74\5d\be\72\fe\b1\de\80\a7\06\dc\9b\74\f1\9b\c1\c1\69\9b\e4\86\47\be\ef\c6\9d\c1\0f\cc\a1\0c\24\6f\2c\e9\2d\aa\84\74\4a\dc\a9\b0\5c\da\88\f9\76\52\51\3e\98\6d\c6\31\a8\c8\27\03\b0\c7\7f\59\bf\f3\0b\e0\c6\47\91\a7\d5\51\63\ca\06\67\29\29\14\85\0a\b7\27\38\21\1b\2e\fc\6d\2c\4d\13\0d\38\53\54\73\0a\65\bb\0a\6a\76\2e\c9\c2\81\85\2c\72\92\a1\e8\bf\a2\4b\66\1a\a8\70\8b\4b\c2\a3\51\6c\c7\19\e8\92\d1\24\06\99\d6\85\35\0e\f4\70\a0\6a\10\16\c1\a4\19\08\6c\37\1e\4c\77\48\27\b5\bc\b0\34\b3\0c\1c\39\4a\aa\d8\4e\4f\ca\9c\5b\f3\6f\2e\68\ee\82\8f\74\6f\63\a5\78\14\78\c8\84\08\02\c7\8c\fa\ff\be\90\eb\6c\50\a4\f7\a3\f9\be\f2\78\71\c6")

  (func $load_be_u32 (param $ptr i32) (result i32)
    (i32.or
      (i32.or
        (i32.shl
          (i32.load8_u (local.get $ptr))
          (i32.const 24))
        (i32.shl
          (i32.load8_u offset=1 (local.get $ptr))
          (i32.const 16)))
      (i32.or
        (i32.shl
          (i32.load8_u offset=2 (local.get $ptr))
          (i32.const 8))
        (i32.load8_u offset=3 (local.get $ptr)))))

  ;; Compress one or more complete 64-byte SHA-256 blocks.
  ;;
  ;; state_ptr points at 8 little-endian u32 state words.
  ;; blocks_ptr points at block_count consecutive 64-byte message blocks.
  (func (export "sha256_compress")
    (param $state_ptr i32)
    (param $blocks_ptr i32)
    (param $block_count i32)
    (local $i i32)
    (local $a i32)
    (local $b i32)
    (local $c i32)
    (local $d i32)
    (local $e i32)
    (local $f i32)
    (local $g i32)
    (local $h i32)
    (local $s0 i32)
    (local $s1 i32)
    (local $temp1 i32)
    (local $temp2 i32)
    (local $w_addr i32)

    (block $done
      (loop $block_loop
        (br_if $done (i32.eqz (local.get $block_count)))

        (local.set $i (i32.const 0))
        (block $first_words_done
          (loop $first_words_loop
            (br_if $first_words_done
              (i32.ge_u (local.get $i) (i32.const 16)))
            (local.set $w_addr
              (i32.add
                (i32.const 1024)
                (i32.shl (local.get $i) (i32.const 2))))
            (i32.store
              (local.get $w_addr)
              (call $load_be_u32
                (i32.add
                  (local.get $blocks_ptr)
                  (i32.shl (local.get $i) (i32.const 2)))))
            (local.set $i
              (i32.add (local.get $i) (i32.const 1)))
            (br $first_words_loop)))

        (local.set $i (i32.const 16))
        (block $schedule_done
          (loop $schedule_loop
            (br_if $schedule_done
              (i32.ge_u (local.get $i) (i32.const 64)))

            (local.set $w_addr
              (i32.add
                (i32.const 1024)
                (i32.shl
                  (i32.sub (local.get $i) (i32.const 15))
                  (i32.const 2))))
            (local.set $s0
              (i32.xor
                (i32.xor
                  (i32.rotr (i32.load (local.get $w_addr)) (i32.const 7))
                  (i32.rotr (i32.load (local.get $w_addr)) (i32.const 18)))
                (i32.shr_u (i32.load (local.get $w_addr)) (i32.const 3))))

            (local.set $w_addr
              (i32.add
                (i32.const 1024)
                (i32.shl
                  (i32.sub (local.get $i) (i32.const 2))
                  (i32.const 2))))
            (local.set $s1
              (i32.xor
                (i32.xor
                  (i32.rotr (i32.load (local.get $w_addr)) (i32.const 17))
                  (i32.rotr (i32.load (local.get $w_addr)) (i32.const 19)))
                (i32.shr_u (i32.load (local.get $w_addr)) (i32.const 10))))

            (i32.store
              (i32.add
                (i32.const 1024)
                (i32.shl (local.get $i) (i32.const 2)))
              (i32.add
                (i32.add
                  (i32.load
                    (i32.add
                      (i32.const 1024)
                      (i32.shl
                        (i32.sub (local.get $i) (i32.const 16))
                        (i32.const 2))))
                  (local.get $s0))
                (i32.add
                  (i32.load
                    (i32.add
                      (i32.const 1024)
                      (i32.shl
                        (i32.sub (local.get $i) (i32.const 7))
                        (i32.const 2))))
                  (local.get $s1))))

            (local.set $i
              (i32.add (local.get $i) (i32.const 1)))
            (br $schedule_loop)))

        (local.set $a (i32.load offset=0 (local.get $state_ptr)))
        (local.set $b (i32.load offset=4 (local.get $state_ptr)))
        (local.set $c (i32.load offset=8 (local.get $state_ptr)))
        (local.set $d (i32.load offset=12 (local.get $state_ptr)))
        (local.set $e (i32.load offset=16 (local.get $state_ptr)))
        (local.set $f (i32.load offset=20 (local.get $state_ptr)))
        (local.set $g (i32.load offset=24 (local.get $state_ptr)))
        (local.set $h (i32.load offset=28 (local.get $state_ptr)))

        (local.set $i (i32.const 0))
        (block $rounds_done
          (loop $rounds_loop
            (br_if $rounds_done
              (i32.ge_u (local.get $i) (i32.const 64)))

            (local.set $s1
              (i32.xor
                (i32.xor
                  (i32.rotr (local.get $e) (i32.const 6))
                  (i32.rotr (local.get $e) (i32.const 11)))
                (i32.rotr (local.get $e) (i32.const 25))))

            (local.set $temp1
              (i32.add
                (i32.add
                  (i32.add
                    (i32.add
                      (local.get $h)
                      (local.get $s1))
                    (i32.xor
                      (i32.and (local.get $e) (local.get $f))
                      (i32.and
                        (i32.xor (local.get $e) (i32.const -1))
                        (local.get $g))))
                  (i32.load
                    (i32.add
                      (i32.const 4096)
                      (i32.shl (local.get $i) (i32.const 2)))))
                (i32.load
                  (i32.add
                    (i32.const 1024)
                    (i32.shl (local.get $i) (i32.const 2))))))

            (local.set $s0
              (i32.xor
                (i32.xor
                  (i32.rotr (local.get $a) (i32.const 2))
                  (i32.rotr (local.get $a) (i32.const 13)))
                (i32.rotr (local.get $a) (i32.const 22))))

            (local.set $temp2
              (i32.add
                (local.get $s0)
                (i32.xor
                  (i32.xor
                    (i32.and (local.get $a) (local.get $b))
                    (i32.and (local.get $a) (local.get $c)))
                  (i32.and (local.get $b) (local.get $c)))))

            (local.set $h (local.get $g))
            (local.set $g (local.get $f))
            (local.set $f (local.get $e))
            (local.set $e
              (i32.add (local.get $d) (local.get $temp1)))
            (local.set $d (local.get $c))
            (local.set $c (local.get $b))
            (local.set $b (local.get $a))
            (local.set $a
              (i32.add (local.get $temp1) (local.get $temp2)))

            (local.set $i
              (i32.add (local.get $i) (i32.const 1)))
            (br $rounds_loop)))

        (i32.store offset=0
          (local.get $state_ptr)
          (i32.add (i32.load offset=0 (local.get $state_ptr)) (local.get $a)))
        (i32.store offset=4
          (local.get $state_ptr)
          (i32.add (i32.load offset=4 (local.get $state_ptr)) (local.get $b)))
        (i32.store offset=8
          (local.get $state_ptr)
          (i32.add (i32.load offset=8 (local.get $state_ptr)) (local.get $c)))
        (i32.store offset=12
          (local.get $state_ptr)
          (i32.add (i32.load offset=12 (local.get $state_ptr)) (local.get $d)))
        (i32.store offset=16
          (local.get $state_ptr)
          (i32.add (i32.load offset=16 (local.get $state_ptr)) (local.get $e)))
        (i32.store offset=20
          (local.get $state_ptr)
          (i32.add (i32.load offset=20 (local.get $state_ptr)) (local.get $f)))
        (i32.store offset=24
          (local.get $state_ptr)
          (i32.add (i32.load offset=24 (local.get $state_ptr)) (local.get $g)))
        (i32.store offset=28
          (local.get $state_ptr)
          (i32.add (i32.load offset=28 (local.get $state_ptr)) (local.get $h)))

        (local.set $blocks_ptr
          (i32.add (local.get $blocks_ptr) (i32.const 64)))
        (local.set $block_count
          (i32.sub (local.get $block_count) (i32.const 1)))
        (br $block_loop))))
)
