#!/data/data/com.termux/files/usr/bin/sh
# 设备医生·手机版 一键安装（Termux）
set -e
echo "== 安装运行依赖：python / openssh / sshpass =="
pkg update -y
pkg install -y python openssh sshpass
echo
echo "== 安装升级功能依赖（paramiko 等，失败不影响体检） =="
pkg install -y python-paramiko python-cryptography python-pynacl python-bcrypt python-yaml || {
  echo "提示：升级依赖未装全。整机升级需要 paramiko；可稍后手动执行："
  echo "  pkg install python-paramiko python-cryptography python-pynacl python-bcrypt python-yaml"
}
echo
echo "安装完成。"
echo "下一步：sh 启动.sh"
