import base64
import hashlib
import unittest
import zlib

from honorfw.erofs import Erofs

NOISE = hashlib.shake_256(b"").hexdigest(512).encode()  # one block that LZ4 cannot shrink
FILES = {
    "short.prop": b"ro.product.model=ALI-NX1\n",  # stored beside its inode
    "block.txt": NOISE,  # fills a block of its own
    "text.prop": NOISE[:256] * 11,  # one LZ4 cluster that copies itself
    "long.txt": NOISE * 24 + bytes(10240),  # needs a dense index, with stored and LZ4 clusters
    **{f"folder/{number:0200}": b"%d" % number for number in range(8)},  # a folder of two blocks
}
# What "mkfs.erofs -zlz4 -b1024" makes of these files, of which the first four have an attribute.
IMAGE = zlib.decompress(
    base64.b85decode(
        b"c-rlqKaX5B5WwGF$b}^QlR!ujNTf-Ha<V=4*cM8WE+-I50fG{H>;c3j8yy=d<)zEVK;mmqMAUo(3J$(O3IyFT?{4>"
        b"aigHPGX`;=H_Q~^}pY8eg+ud%4K}AL7Rh7T~{CoeON87)h6aB()Wq9ie?_6Gvv**}veCOcc`OklCc7C`$U-YtA?0#"
        b"SGF8bs1ay`6$X1Kq+KM<MPab-DvF>D;`UyA<mQvXUU`svJ({*65UWvR0~zq)+qw&-T5-xGanYpd?e>4&Ywy#>#ATH"
        b"oE7-~M*I`|-Q^?qciC?)=W8-#b#C>EXt(cYk)|$l=}5wUR$3{#<@ie3t7kP5eLml=Zvw(W-Wr7F)OGt?yjB{@M1`&"
        b"%d@8POxrsW#7gB^SAj7`ws8lnO**193`F~J}tj;jr-3g_Me-~n`hO>6V|^znYX7{e||FWPO*L(OE|^)i<5bOiuG?y"
        b"=EDo}@3H3ATs5_%)GRoF3fyb-(0g?rm|AeXpsUH&<Z3YFB6{pCM0DI@XyjXKi3~eqsG4AGZWwFGj*%%jOFsLUOZ5r"
        b"8aap#b3N@0i-Fn+IqD8J2vTT_hQS7am>O<+!$VBIWQqL|!teumuWO}IyT?zm`cZwl+<d9hQbTI~k<k68BVwz}VQy?"
        b"3xwLRnzoGVzVStL%#(5!RT<POzxYuQ7^(#c~guA#Ffl0m{EwvhxO_*R&p_7np~aWgs?4QI4IiiH&uiE**yZYZQC9{"
        b"1F_b>D5xMU0W9!AA=i9S15!oV32TY!WmHQ8hVp>R=2T2{;DBmVLD?F)=Vu4Zu~xA=&B08K{kNG#pIn5(bw_wj4P?A"
        b"%|F9@-`F1n2HVDoKFoP_ts+y5-twKiU}E;cp+(_luZVSSOjX+3`?AoBOfHhQWa3dP;5R%=8TX{<y;V@ZZK76Qg?DT"
        b"Nz{!m&}#D?&>%n$O*}*6&{(owA`~IED%oYpF2a~|G00MFt-Dg#6o6u4g$Uk<#y%UdjmdUz(J)(^ASM~uh%v335K6K"
        b"V^j1PFzBuA)D1j7>cxJM7a*$Mt<h;O`PWi+jdsq)f4v5*x{-HC6>TCwb4ief*GL|4|Zv|s79INC@f<0C%=2pc93A7"
        b"KK$QP1|kUWJ5frJRjq=02R_+nX#2$@Bbx~$@H!{DupzI4ZOGL8k5O6^X<=RCDkP4pz}Sp=zrY^C0k^G&Kl>Kud`me"
        b"o}%M#z;4k|5`lM`t>O6r*@Qmcm%m7Lj5W&WT(|#h@>VLzJV~73E*~SN@fM<zM+%{*`~_U-?)5m4D@5`B(mxf8}5KS"
        b"N@fM<zM+%{*`~_U-?)5m4D@5`B(mxf8}5KSN@fM<zM+%{*`~_U-?)5m4D@5`B(mxf8}5KSN@fM<zM+%{*`~_U-?)5"
        b"m4D@5`B(mxf8}5KSN@fM<zM+%{*`~_U-?)5m4D@5`B(mxf8}5KSN@fM<zM+%{*`~_U-?)5m4D@5`B(m5oPX_rq@uD"
        b"W^3gCmY!LK3^7c)Qm&z+82ajI$f4jr%nEyvN51$<M*V`Cwo?Cr|9JX{jmQRlRw9STVOZ{KbA1+^dIGYW>F7*c+v%#"
        b"!~_%-n(tcf4ECVs>d`!7B?y1z6Ww~Bmv|Ha4pNS@R?a4Ki_Hui@b!~1)i`?Ckb=H7cJ^cQ?{vIbAlpK#hkH0sZeip"
        b"onXtKPUbCjE1_MPKzb{Zz<a^%#9ue(P5}|1Nr7>OXHB_RKXZFO%3c@x!f&AMjH0{~x)Y!OZ"
    )
)
TEXT_COMPRESSION = 1584  # where text.prop describes its compression
BLOCK_INODE = 1376  # where the inode of block.txt starts


def image_of(data: bytes) -> Erofs:
    return Erofs(lambda offset, length: data[offset : offset + length])


def changed(offset: int, value: int) -> Erofs:
    data = bytearray(IMAGE)
    data[offset] = value
    return image_of(bytes(data))


class ErofsTest(unittest.TestCase):
    def test_reads_every_kind_of_file(self):
        image = image_of(IMAGE)
        for path, content in FILES.items():
            self.assertEqual(image.read(path), content, path)

    def test_missing_files_and_folders_read_as_none(self):
        image = image_of(IMAGE)
        for path in ("nothing", "folder", "folder/nothing", "short.prop/nothing"):
            self.assertIsNone(image.read(path), path)

    def test_small_file_needs_little_of_the_image(self):
        lengths = []

        def read(offset: int, length: int) -> bytes:
            lengths.append(length)
            return IMAGE[offset : offset + length]

        Erofs(read).read("short.prop")
        self.assertLess(sum(lengths), 1000)

    def test_other_file_systems_are_refused(self):
        with self.assertRaisesRegex(ValueError, "not an EROFS image"):
            image_of(bytes(4096))

    def test_unknown_compression_and_layout_are_refused(self):
        with self.assertRaisesRegex(ValueError, "unsupported EROFS compression"):
            changed(TEXT_COMPRESSION + 6, 1).read("text.prop")
        with self.assertRaisesRegex(ValueError, "unsupported EROFS file layout"):
            changed(BLOCK_INODE, 4 << 1).read("block.txt")


if __name__ == "__main__":
    unittest.main()
